import os
import time
import datetime
import asyncio
import threading
import logging
from typing import Optional, Dict, Any, List, Set, Tuple
import cv2
import numpy as np

from backend.app.config import settings
from backend.app.db import SessionLocal
from backend.app.models import AnimalTrack, AnimalMetricSnapshot, FlockMetric
from backend.app.sources.base import FrameSource
from backend.app.sources.file_source import FileSource
from backend.app.sources.rtsp_source import RTSPSource
from backend.app.vision.detector import LivestockDetector
from backend.app.vision.tracker_state import TrackerPool, AnimalTrackState
from backend.app.vision.annotator import FrameAnnotator
from backend.app.vision.heatmap import HeatmapAccumulator
from backend.app.analysis.metrics import compute_flock_metrics
from backend.app.analysis.anomalies import AnomalyDetector, AnomalyFinding
from backend.app.analysis.health_score import compute_animal_health_score, compute_flock_health_score
from backend.app.analysis.baseline import BaselineEngine
from backend.app.services.recorder import VideoClipRecorder
from backend.app.alerts.engine import AlertEngine
from backend.app.analysis.optical_flow import FlockFlowAnalyzer
from backend.app.vision.density_counter import FlockDensityCounter
from backend.app.analysis.immobile import ImmobileBirdDetector
from backend.app.vision.camera_guard import CameraGuard
from backend.app.analysis.zones import BarnZoneManager

logger = logging.getLogger("chickcheck.pipeline")


class LivestockPipeline:
    """
    Main asynchronous/threaded video processing engine.
    Ingests frames from FrameSource, runs YOLO11 ByteTrack, updates kinematic states,
    computes flock metrics, detects anomalies, dispatches alerts, and yields MJPEG & SSE.
    """

    def __init__(self):
        self.running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

        # Source
        self.source: Optional[FrameSource] = None
        self.source_status: str = "stopped"  # stopped, live, reconnecting, failed
        self.last_frame_time: float = 0.0
        self.current_fps: float = 0.0

        # Subsystems
        self.recorder = VideoClipRecorder(buffer_seconds=15.0)
        self.alert_engine = AlertEngine(self.recorder)
        self.tracker_pool = TrackerPool(
            track_lost_seconds=settings.TRACK_LOST_SECONDS,
            max_trail_points=settings.MAX_TRAIL_POINTS,
        )
        self.heatmap = HeatmapAccumulator(width=640, height=360)
        self.detector: Optional[LivestockDetector] = None
        self.anomaly_detector: Optional[AnomalyDetector] = None

        # Commercial flock analytical engines (flock-level trustworthy signals)
        self.flow_analyzer = FlockFlowAnalyzer(grid_size=(8, 8))
        self.density_counter = FlockDensityCounter(history_size=15)
        self.immobile_detector = ImmobileBirdDetector(min_duration_s=25.0)
        self.camera_guard = CameraGuard()
        self.zone_manager = BarnZoneManager()

        # Latest frame buffer for zero-lag MJPEG streaming
        self._latest_jpeg: Optional[bytes] = None
        self._frame_seq: int = 0
        self._frame_waiters: Set[asyncio.Event] = set()
        self._client_overlays: bool = False
        self._show_heatmap_overlay: bool = False
        self._is_enhanced: bool = False
        self._show_boxes: bool = True
        self._show_trails: bool = False
        self._show_clusters: bool = False
        self._show_flow: bool = False
        self._show_zones: bool = False
        self._box_shape: str = "box"

        # Decoupled inference worker state (latest-frame-wins, never blocks capture)
        self._inference_thread: Optional[threading.Thread] = None
        self._inference_event = threading.Event()
        self._inference_busy: bool = False
        self._pending_inference: Optional[Tuple[np.ndarray, float, int]] = None
        self._latest_tracks: List[AnimalTrackState] = []
        self._latest_immobile_cands: List[Dict[str, Any]] = []
        self._latest_clusters: Optional[List[Any]] = None
        self._latest_density_info: Dict[str, Any] = {"count": 0, "uncertainty": 0, "method": "box_tracking"}
        self._latest_overlay: Dict[str, Any] = {"tracks": [], "clusters": [], "zones": []}

        # Live stats cache
        self._latest_stats: Dict[str, Any] = {
            "species": settings.SPECIES,
            "count": 0,
            "active_count": 0,
            "idle_count": 0,
            "activity_index": 50.0,
            "flock_health_score": 100.0,
            "dispersion": 0.0,
            "crowding_index": 0.0,
            "mean_speed_norm": 0.0,
            "status": "healthy",
            "fps": 0.0,
            "timestamp": time.time(),
            "source_status": "initializing",
            "species_counts": {},
            "max_cluster_size": 0,
            "is_enhanced": False,
            "density_count": 0,
            "uncertainty": 0,
            "count_min": 0,
            "count_max": 0,
            "density_regime": "sparse_box",
            "density_method": "box_tracking",
            "optical_flow_activity": 50.0,
            "zone_occupancy": {},
            "immobile_candidates_count": 0,
        }

        # SSE Client Queues
        self._sse_clients: Set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def initialize_source(self) -> None:
        """Instantiates and opens the configured FrameSource."""
        src_str = settings.VIDEO_SOURCE.strip()
        if src_str.startswith("rtsp://") or src_str.startswith("http://") or src_str.startswith("https://"):
            logger.info(f"Configured network video source: {src_str}")
            self.source = RTSPSource(src_str)
        else:
            logger.info(f"Configured local file video source: {src_str}")
            self.source = FileSource(src_str)

        self.source.open()
        self.source_status = "live"

    def start(self) -> None:
        """Starts detector and launches the background processing thread."""
        if self.running:
            return

        logger.info("Starting ChickCheck Livestock Pipeline...")
        self.initialize_source()

        # Initialize detector and anomaly detector
        self.detector = LivestockDetector()
        profile = settings.get_species_profile()
        thresholds = settings.get_active_thresholds()
        self.anomaly_detector = AnomalyDetector(thresholds, profile)

        self.running = True
        self._inference_thread = threading.Thread(target=self._inference_loop, name="LivestockInferenceWorker", daemon=True)
        self._inference_thread.start()
        self._thread = threading.Thread(target=self._run_loop, name="LivestockPipelineWorker", daemon=True)
        self._thread.start()
        logger.info("ChickCheck Livestock Pipeline running (decoupled capture + inference).")

    def stop(self) -> None:
        """Gracefully halts pipeline, releases video sources, and flushes resources."""
        logger.info("Stopping Livestock Pipeline...")
        self.running = False
        self._inference_event.set()
        self._notify_frame_waiters()
        try:
            self._broadcast_sse("shutdown", {"status": "stopped"})
        except Exception:
            pass

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._inference_thread and self._inference_thread.is_alive():
            self._inference_thread.join(timeout=2.0)

        if self.source:
            try:
                self.source.close()
            except Exception as e:
                logger.warning(f"Error closing FrameSource: {e}")
            self.source = None

        self.source_status = "stopped"
        logger.info("Livestock Pipeline stopped.")

    def _run_loop(self) -> None:
        frame_counter = 0
        fps_timer = time.time()
        fps_frame_count = 0
        last_retention_check = time.time()

        while self.running:
            try:
                if self.source is None:
                    time.sleep(0.1)
                    continue

                raw_frame, ts = self.source.read()
                self.last_frame_time = time.time()
                frame_counter += 1
                fps_frame_count += 1

                # Calculate capture/stream FPS
                now = time.time()
                if now - fps_timer >= 1.0:
                    self.current_fps = fps_frame_count / (now - fps_timer)
                    fps_frame_count = 0
                    fps_timer = now

                # Add raw frame to ring buffer for pre-incident clip generation
                self.recorder.add_frame(raw_frame, ts, fps=self.source.fps)

                # Hand off latest frame to background inference worker without blocking video stream
                is_inference_frame = (frame_counter % max(1, settings.PROCESS_EVERY_N) == 0)
                if is_inference_frame and self.detector is not None and not self._inference_busy:
                    with self._lock:
                        self._pending_inference = (raw_frame.copy(), ts, frame_counter)
                    self._inference_event.set()

                # Read latest inference results atomically
                with self._lock:
                    active_tracks = list(self._latest_tracks)
                    flock_status = self._latest_stats.get("status", "healthy")
                    flock_health_score = self._latest_stats.get("flock_health_score", 100.0)
                    clusters = self._latest_clusters
                    immobile_cands = list(self._latest_immobile_cands)
                    density_info = dict(self._latest_density_info)
                    use_client_overlays = (
                        self._client_overlays
                        and not self._show_heatmap_overlay
                        and not self._show_flow
                    )

                if use_client_overlays:
                    # Stream clean video (cap width at 1280px for bandwidth efficiency)
                    ih, iw = raw_frame.shape[:2]
                    if iw > 1280:
                        scale = 1280.0 / iw
                        stream_frame = cv2.resize(raw_frame, (1280, int(ih * scale)), interpolation=cv2.INTER_AREA)
                    else:
                        stream_frame = raw_frame
                else:
                    # Server-side annotated frame (used when heatmap/flow or legacy mode is active)
                    stream_frame = FrameAnnotator.annotate(
                        frame=raw_frame,
                        tracks=active_tracks,
                        flock_status=flock_status,
                        flock_health_score=flock_health_score,
                        fps=self.current_fps,
                        timestamp=ts,
                        species=settings.SPECIES,
                        heatmap=self.heatmap,
                        show_heatmap=self._show_heatmap_overlay,
                        was_enhanced=self._is_enhanced,
                        clusters=clusters,
                        show_boxes=self._show_boxes,
                        show_trails=self._show_trails,
                        show_clusters=self._show_clusters,
                        box_shape=self._box_shape,
                        show_flow=self._show_flow,
                        flow_analyzer=self.flow_analyzer,
                        zone_manager=self.zone_manager,
                        show_zones=self._show_zones,
                        immobile_candidates=immobile_cands,
                        density_info=density_info,
                    )

                encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 78]
                success, encoded_jpg = cv2.imencode(".jpg", stream_frame, encode_param)
                if success:
                    with self._lock:
                        self._latest_jpeg = encoded_jpg.tobytes()
                        self._frame_seq += 1
                    self._notify_frame_waiters()

                # Run file retention cleanup once per hour
                if now - last_retention_check >= 3600.0:
                    last_retention_check = now
                    threading.Thread(target=VideoClipRecorder.cleanup_retention, args=(settings.RETENTION_DAYS,), daemon=True).start()

            except Exception as e:
                logger.error(f"Error in pipeline capture loop: {e}", exc_info=True)
                time.sleep(0.5)

    def _inference_loop(self) -> None:
        """Dedicated background worker for YOLO+ByteTrack, optical flow, and anomaly detection."""
        last_db_flock_save = 0.0

        while self.running:
            self._inference_event.wait(timeout=0.5)
            self._inference_event.clear()
            if not self.running:
                break

            with self._lock:
                item = self._pending_inference
                self._pending_inference = None

            if item is None or self.detector is None:
                continue

            raw_frame, ts, frame_counter = item
            self._inference_busy = True
            try:
                detections, was_enhanced = self.detector.track(
                    raw_frame,
                    imgsz=settings.INFER_IMGSZ,
                    conf=settings.CONF_THRESHOLD,
                    enhance_low_res=settings.ENHANCE_LOW_RES,
                    max_det=settings.MAX_DET,
                )
                self._is_enhanced = was_enhanced

                idle_thr = settings.get_active_thresholds().inactivity_speed_norm
                matched = self.tracker_pool.update_detections(
                    detections, ts, idle_speed_threshold_norm=idle_thr, frame=raw_frame
                )
                animal_bboxes: Dict[int, Tuple[float, float, float, float]] = {}
                for det, track in matched:
                    bbox = det["bbox"]
                    animal_bboxes[track.animal_id] = bbox

                    if self.detector.classifier is not None and (frame_counter % 10 == 0):
                        x1, y1, x2, y2 = map(int, bbox)
                        fh, fw = raw_frame.shape[:2]
                        crop = raw_frame[max(0, y1):min(fh, y2), max(0, x1):min(fw, x2)]
                        if crop.size > 0:
                            track.cls_prob_healthy = self.detector.classify_crop(crop)

                    compute_animal_health_score(track, track.cls_prob_healthy)

                self.tracker_pool.prune_lost_tracks(ts)
                active_tracks = self.tracker_pool.get_active_tracks()

                centroids = [t.last_centroid for t in active_tracks]
                self.heatmap.update(centroids, raw_frame.shape[1], raw_frame.shape[0])

                h, w = raw_frame.shape[:2]
                flock_metrics = compute_flock_metrics(
                    active_tracks,
                    frame_width=w,
                    frame_height=h,
                    inactivity_speed_norm=settings.get_active_thresholds().inactivity_speed_norm,
                )

                flow_metrics = self.flow_analyzer.update(raw_frame)
                density_est = self.density_counter.estimate(
                    raw_frame,
                    box_count=len(active_tracks),
                    tracks=active_tracks,
                )
                immobile_cands = self.immobile_detector.update(
                    raw_frame,
                    timestamp=ts,
                    active_flock_motion=(flow_metrics["activity_index"] > 25.0),
                )
                zone_occupancy = self.zone_manager.compute_zone_occupancy(centroids, (w, h))

                flock_metrics["optical_flow_activity"] = flow_metrics["activity_index"]
                flock_metrics["flow_variance"] = flow_metrics["variance"]
                flock_metrics["density_regime"] = density_est.regime
                flock_metrics["density_count"] = density_est.count
                flock_metrics["uncertainty"] = density_est.uncertainty
                flock_metrics["count_min"] = density_est.count_min
                flock_metrics["count_max"] = density_est.count_max
                flock_metrics["density_method"] = density_est.method
                flock_metrics["smoothed_count"] = density_est.count
                flock_metrics["zone_occupancy_pcts"] = zone_occupancy

                cam_fault = self.camera_guard.check(raw_frame) if (frame_counter % 15 == 0) else None

                flock_status = "healthy"
                flock_health_score = 100.0
                if self.anomaly_detector is not None:
                    db = SessionLocal()
                    try:
                        curr_hour = time.localtime(ts).tm_hour
                        baseline_data = BaselineEngine.get_baseline_for_hour(db, settings.SPECIES, curr_hour)
                        findings = self.anomaly_detector.evaluate(
                            current_time=ts,
                            tracks=active_tracks,
                            flock_metrics=flock_metrics,
                            baseline_data=baseline_data,
                            current_hour=curr_hour,
                        )

                        if cam_fault:
                            findings.append(
                                AnomalyFinding(
                                    rule_name="camera_fault",
                                    animal_id=None,
                                    severity="critical" if cam_fault.get("severity") == "critical" else "warning",
                                    title=f"Camera Operational Fault: {cam_fault.get('type', '').replace('_', ' ').title()}",
                                    description=cam_fault.get("description", "Camera fault detected"),
                                    confidence=0.95,
                                    metadata=cam_fault,
                                )
                            )

                        if immobile_cands:
                            for cand in immobile_cands:
                                findings.append(
                                    AnomalyFinding(
                                        rule_name="immobile_bird_candidate",
                                        animal_id=None,
                                        severity="critical" if cand["duration_s"] >= 60.0 else "warning",
                                        title=f"Immobile Bird Candidate ({round(cand['duration_s'], 1)}s)",
                                        description=f"Stationary bird detected at ({int(cand['centroid'][0])}, {int(cand['centroid'][1])}) for {round(cand['duration_s'], 1)}s while flock is moving. Manual inspection advised.",
                                        confidence=cand["confidence"],
                                        metadata={"candidate_id": cand["candidate_id"], "duration_s": cand["duration_s"], "bbox": cand["bbox"]},
                                    )
                                )

                        active_flock_anomalies = [f.rule_name for f in findings if f.animal_id is None]
                        flock_health_score, flock_status = compute_flock_health_score(
                            active_tracks,
                            flock_metrics,
                            active_flock_anomalies,
                        )

                        if findings:
                            self._schedule_alert_dispatch(findings, raw_frame, animal_bboxes)

                        if frame_counter % 100 == 0 and len(active_tracks) > 0:
                            BaselineEngine.update_baseline_sample(
                                db,
                                settings.SPECIES,
                                curr_hour,
                                flock_metrics["optical_flow_activity"],
                                flock_metrics["mean_speed_norm"],
                            )
                    finally:
                        db.close()

                stats_dict = {
                    "species": settings.SPECIES,
                    "count": flock_metrics["count"],
                    "active_count": flock_metrics["active_count"],
                    "idle_count": flock_metrics["idle_count"],
                    "activity_index": flock_metrics["optical_flow_activity"],
                    "flock_health_score": flock_health_score,
                    "dispersion": flock_metrics["dispersion"],
                    "crowding_index": flock_metrics["crowding_index"],
                    "mean_speed_norm": flock_metrics["mean_speed_norm"],
                    "status": flock_status,
                    "fps": round(self.current_fps, 1),
                    "timestamp": ts,
                    "source_status": self.source_status,
                    "species_counts": flock_metrics.get("species_counts", {}),
                    "max_cluster_size": flock_metrics.get("max_cluster_size", 0),
                    "is_enhanced": self._is_enhanced,
                    "density_count": density_est.count,
                    "uncertainty": density_est.uncertainty,
                    "count_min": density_est.count_min,
                    "count_max": density_est.count_max,
                    "density_regime": density_est.regime,
                    "density_method": density_est.method,
                    "optical_flow_activity": flow_metrics["activity_index"],
                    "zone_occupancy": zone_occupancy,
                    "immobile_candidates_count": len(immobile_cands),
                }

                overlay_payload = self._build_overlay_payload(
                    active_tracks, w, h, flock_metrics.get("clusters") or []
                )

                with self._lock:
                    self._latest_tracks = list(active_tracks)
                    self._latest_immobile_cands = list(immobile_cands)
                    self._latest_clusters = flock_metrics.get("clusters")
                    self._latest_density_info = {
                        "count": density_est.count,
                        "uncertainty": density_est.uncertainty,
                        "method": density_est.method,
                    }
                    self._latest_stats = stats_dict
                    self._latest_overlay = overlay_payload

                self._broadcast_sse("overlay_tick", overlay_payload)

                now = time.time()
                if now - last_db_flock_save >= 1.0:
                    last_db_flock_save = now
                    self._broadcast_sse("metrics_tick", stats_dict)
                    self._persist_flock_snapshot(stats_dict, active_tracks)

            except Exception as e:
                logger.error(f"Error in inference worker: {e}", exc_info=True)
            finally:
                self._inference_busy = False

    def _build_overlay_payload(
        self,
        tracks: List[AnimalTrackState],
        w: int,
        h: int,
        clusters: List[Any],
    ) -> Dict[str, Any]:
        """Builds compact normalized [0..1] overlay coordinates for client-side canvas rendering."""
        fw = float(max(1, w))
        fh = float(max(1, h))
        track_items = []
        for t in tracks:
            x1, y1, x2, y2 = t.last_bbox
            trail_pts = [
                [round(pt[0] / fw, 4), round(pt[1] / fh, 4)]
                for pt in list(t.trail)[-15:]
            ]
            track_items.append({
                "id": t.animal_id,
                "bbox": [round(x1 / fw, 4), round(y1 / fh, 4), round(x2 / fw, 4), round(y2 / fh, 4)],
                "status": t.status,
                "health": round(t.health_score, 0),
                "trail": trail_pts,
            })

        cluster_items = []
        for cl in clusters:
            if isinstance(cl, dict) and "centroid" in cl:
                cx, cy = cl["centroid"]
                cluster_items.append({
                    "cx": round(cx / fw, 4),
                    "cy": round(cy / fh, 4),
                    "r": round(float(cl.get("radius", 60.0)) / fw, 4),
                    "size": cl.get("size", 0),
                })

        zone_items = []
        for z in getattr(self.zone_manager, "zones", []):
            pts = getattr(z, "polygon", None) or getattr(z, "points", None)
            if pts:
                zone_items.append({
                    "name": getattr(z, "name", "Zone"),
                    "points": [[round(p[0] / fw, 4), round(p[1] / fh, 4)] for p in pts],
                })

        return {"tracks": track_items, "clusters": cluster_items, "zones": zone_items}

    def _persist_flock_snapshot(self, stats: Dict[str, Any], tracks: List[AnimalTrackState]) -> None:
        """Saves current metrics to SQLite/Postgres."""
        def _save():
            db = SessionLocal()
            try:
                fm = FlockMetric(
                    species=stats["species"],
                    count=stats["count"],
                    active_count=stats["active_count"],
                    idle_count=stats["idle_count"],
                    mean_speed_norm=stats["mean_speed_norm"],
                    activity_index=stats["activity_index"],
                    dispersion=stats["dispersion"],
                    crowding_index=stats["crowding_index"],
                    flock_health_score=stats["flock_health_score"],
                    status=stats["status"],
                    fps=stats["fps"],
                )
                db.add(fm)

                # Update or insert tracked animals
                now_dt = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                for t in tracks:
                    rec = db.query(AnimalTrack).filter(AnimalTrack.animal_id == t.animal_id).first()
                    if not rec:
                        rec = AnimalTrack(
                            animal_id=t.animal_id,
                            species=t.species or settings.SPECIES,
                            first_seen=now_dt,
                            last_seen=now_dt,
                            status=t.status,
                            health_score=t.health_score,
                            total_distance_px=t.total_distance_px,
                            total_idle_seconds=t.total_idle_seconds,
                            last_speed_norm=t.last_speed_norm,
                            active=True,
                        )
                        db.add(rec)
                    else:
                        rec.last_seen = now_dt
                        rec.species = t.species or rec.species
                        rec.status = t.status
                        rec.health_score = t.health_score
                        rec.total_distance_px = t.total_distance_px
                        rec.total_idle_seconds = t.total_idle_seconds
                        rec.last_speed_norm = t.last_speed_norm
                        rec.active = True

                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"Error persisting snapshot to DB: {e}")
            finally:
                db.close()

        threading.Thread(target=_save, daemon=True).start()

    def _schedule_alert_dispatch(self, findings: List[Any], frame: np.ndarray, bboxes: Dict[int, Any]) -> None:
        """Launches async task to process alert findings without stalling video loop."""
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._dispatch_findings_async(findings, frame, bboxes),
                self._loop,
            )

    async def _dispatch_findings_async(self, findings: List[Any], frame: np.ndarray, bboxes: Dict[int, Any]) -> None:
        db = SessionLocal()
        try:
            await self.alert_engine.process_findings(
                db=db,
                findings=findings,
                current_frame=frame,
                animal_bboxes=bboxes,
                sse_broadcast_callback=self._broadcast_sse_coro,
            )
        finally:
            db.close()

    def _broadcast_sse(self, event_type: str, data: Dict[str, Any]) -> None:
        if self._loop and self._loop.is_running():
            msg = {"type": event_type, "data": data}
            self._loop.call_soon_threadsafe(self._put_sse_msg, msg)

    def _put_sse_msg(self, msg: Dict[str, Any]) -> None:
        dead_queues = set()
        for q in list(self._sse_clients):
            try:
                q.put_nowait(msg)
            except Exception:
                dead_queues.add(q)
        for dq in dead_queues:
            self._sse_clients.discard(dq)

    async def _broadcast_sse_coro(self, event_type: str, data: Dict[str, Any]) -> None:
        self._put_sse_msg({"type": event_type, "data": data})

    def subscribe_sse(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._sse_clients.add(q)
        return q

    def unsubscribe_sse(self, q: asyncio.Queue) -> None:
        self._sse_clients.discard(q)

    def get_latest_jpeg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_jpeg

    def _notify_frame_waiters(self) -> None:
        if self._loop and self._loop.is_running() and self._frame_waiters:
            self._loop.call_soon_threadsafe(self._set_frame_events)

    def _set_frame_events(self) -> None:
        for ev in list(self._frame_waiters):
            ev.set()

    async def wait_for_next_frame(self, last_seq: int, timeout: float = 0.5) -> Tuple[int, Optional[bytes]]:
        with self._lock:
            if self._frame_seq != last_seq and self._latest_jpeg is not None:
                return self._frame_seq, self._latest_jpeg

        ev = asyncio.Event()
        self._frame_waiters.add(ev)
        try:
            with self._lock:
                if self._frame_seq != last_seq and self._latest_jpeg is not None:
                    return self._frame_seq, self._latest_jpeg
            try:
                await asyncio.wait_for(ev.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            with self._lock:
                return self._frame_seq, self._latest_jpeg
        finally:
            self._frame_waiters.discard(ev)

    def get_latest_overlay(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._latest_overlay)

    def get_latest_stats(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._latest_stats)

    def toggle_heatmap_overlay(self, enable: Optional[bool] = None) -> bool:
        if enable is not None:
            self._show_heatmap_overlay = enable
        else:
            self._show_heatmap_overlay = not self._show_heatmap_overlay
        return self._show_heatmap_overlay

    def set_annotation_style(
        self,
        show_boxes: Optional[bool] = None,
        box_shape: Optional[str] = None,
        show_trails: Optional[bool] = None,
        show_clusters: Optional[bool] = None,
        show_flow: Optional[bool] = None,
        show_zones: Optional[bool] = None,
        client_overlays: Optional[bool] = None,
    ) -> None:
        if show_boxes is not None:
            self._show_boxes = show_boxes
        if box_shape is not None:
            self._box_shape = box_shape
        if show_trails is not None:
            self._show_trails = show_trails
        if show_clusters is not None:
            self._show_clusters = show_clusters
        if show_flow is not None:
            self._show_flow = show_flow
        if show_zones is not None:
            self._show_zones = show_zones
        if client_overlays is not None:
            self._client_overlays = client_overlays


# Global pipeline singleton
pipeline = LivestockPipeline()

