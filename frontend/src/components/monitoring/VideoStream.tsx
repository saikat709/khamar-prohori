"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Maximize2, Minimize2, Pause, Play, RefreshCw, SlidersHorizontal, VideoOff, WifiOff } from "lucide-react";
import { useLanguage } from "@/lib/LanguageContext";
import { useLiveData } from "@/lib/LiveDataContext";
import { usePwa } from "@/lib/PwaContext";
import { countDisplay, cn } from "@/lib/format";

export type BoxShape = "box" | "corners" | "solid" | "ellipse" | "reticle";

export interface OverlayPrefs {
  show_boxes: boolean;
  box_shape: BoxShape;
  show_flow: boolean;
  show_zones: boolean;
  heatmap: boolean;
  show_trails: boolean;
  show_clusters: boolean;
}

const DEFAULT_PREFS: OverlayPrefs = {
  show_boxes: true,
  box_shape: "box",
  show_flow: false,
  show_zones: false,
  heatmap: false,
  show_trails: false,
  show_clusters: false,
};

const PREFS_KEY = "chickcheck_overlays";

/**
 * Overlay flags are applied server-side to the single annotated stream, so the
 * preview (Overview) and the full view (Live) must request the same set —
 * otherwise opening one page would silently reset the other's toggles.
 */
export function useOverlayPrefs() {
  const [prefs, setPrefs] = useState<OverlayPrefs>(DEFAULT_PREFS);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    try {
      const raw = localStorage.getItem(PREFS_KEY);
      if (raw) setPrefs({ ...DEFAULT_PREFS, ...JSON.parse(raw) });
    } catch {}
    setReady(true);
  }, []);

  const update = useCallback((patch: Partial<OverlayPrefs>) => {
    setPrefs((p) => {
      const next = { ...p, ...patch };
      try {
        localStorage.setItem(PREFS_KEY, JSON.stringify(next));
      } catch {}
      return next;
    });
  }, []);

  return { prefs, update, ready };
}

/** Phones and Data-Saver users should opt in to video (MJPEG is bandwidth-heavy). */
function shouldDeferAutoplay() {
  if (typeof window === "undefined") return true;
  const conn = (navigator as unknown as { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
  if (conn?.saveData) return true;
  if (conn?.effectiveType && /(^|-)2g|3g/.test(conn.effectiveType)) return true;
  return window.matchMedia("(max-width: 767px)").matches;
}

export function VideoStream({
  prefs,
  ready,
  compact = false,
  autoStart = "auto",
  className,
}: {
  prefs: OverlayPrefs;
  ready: boolean;
  compact?: boolean;
  /** "auto" = start unless on a phone / Data Saver; true = always start. */
  autoStart?: "auto" | boolean;
  className?: string;
}) {
  const { t, num } = useLanguage();
  const { stats, overlay } = useLiveData();
  const { online } = usePwa();
  const [error, setError] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [nonce, setNonce] = useState(() => Date.now());
  const frameRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [boxTick, setBoxTick] = useState(0);

  // Playback intent vs. environment: the <img> only exists while all allow it,
  // so the MJPEG connection is genuinely closed whenever we are not showing it.
  const [wanted, setWanted] = useState<boolean | null>(null);
  const [hidden, setHidden] = useState(false);
  const [offscreen, setOffscreen] = useState(false);
  const [pseudoFull, setPseudoFull] = useState(false);
  const [nativeFull, setNativeFull] = useState(false);

  useEffect(() => {
    setWanted(autoStart === true ? true : !shouldDeferAutoplay());
  }, [autoStart]);

  useEffect(() => {
    const onVis = () => setHidden(document.visibilityState === "hidden");
    onVis();
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);

  useEffect(() => {
    const el = frameRef.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver(([e]) => setOffscreen(!e.isIntersecting), { rootMargin: "100px" });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  useEffect(() => {
    const onFs = () => setNativeFull(document.fullscreenElement === frameRef.current);
    document.addEventListener("fullscreenchange", onFs);
    return () => document.removeEventListener("fullscreenchange", onFs);
  }, []);

  // Escape closes the in-page fullscreen fallback.
  useEffect(() => {
    if (!pseudoFull) return;
    const h = (e: KeyboardEvent) => e.key === "Escape" && setPseudoFull(false);
    window.addEventListener("keydown", h);
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", h);
      document.body.style.overflow = prev;
    };
  }, [pseudoFull]);

  // Only pixel-level server overlays (heatmap, optical flow) require restarting the stream.
  // Boxes, trails, clusters, and zones are rendered instantaneously on the client <canvas>.
  const src = useMemo(() => {
    const q = new URLSearchParams({
      client_overlays: "true",
      heatmap: String(prefs.heatmap),
      show_flow: String(prefs.show_flow),
      _t: String(nonce),
    });
    return `/api/stream/video?${q.toString()}`;
  }, [prefs.heatmap, prefs.show_flow, nonce]);

  const isFull = pseudoFull || nativeFull;
  const active = ready && wanted === true && online && !hidden && (!offscreen || isFull);

  useEffect(() => {
    setError(false);
    setLoaded(false);
  }, [src, active]);

  useEffect(() => {
    const el = imgRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => setBoxTick((n) => n + 1));
    ro.observe(el);
    return () => ro.disconnect();
  }, [active, loaded]);

  // Draw crisp, zero-reconnect client-side overlays on the <canvas>
  useEffect(() => {
    const canvas = canvasRef.current;
    const img = imgRef.current;
    if (!canvas || !img || !active || !loaded) return;

    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const rect = img.getBoundingClientRect();
    const cw = Math.max(1, Math.round(rect.width));
    const ch = Math.max(1, Math.round(rect.height));
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw;
      canvas.height = ch;
    }
    ctx.clearRect(0, 0, cw, ch);

    // Compute fitted image bounds inside object-contain
    const nw = img.naturalWidth || cw;
    const nh = img.naturalHeight || ch;
    const scale = Math.min(cw / nw, ch / nh);
    const dw = nw * scale;
    const dh = nh * scale;
    const ox = (cw - dw) / 2;
    const oy = (ch - dh) / 2;

    if (prefs.show_zones && overlay.zones?.length) {
      ctx.save();
      ctx.strokeStyle = "rgba(159, 211, 255, 0.85)";
      ctx.fillStyle = "rgba(159, 211, 255, 0.10)";
      ctx.lineWidth = 1.5;
      for (const z of overlay.zones) {
        if (!z.points.length) continue;
        ctx.beginPath();
        z.points.forEach(([px, py], idx) => {
          const x = ox + px * dw;
          const y = oy + py * dh;
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }
      ctx.restore();
    }

    if (prefs.show_clusters && overlay.clusters?.length) {
      ctx.save();
      ctx.strokeStyle = "rgba(255, 167, 38, 0.9)";
      ctx.fillStyle = "rgba(255, 167, 38, 0.14)";
      ctx.lineWidth = 2;
      for (const cl of overlay.clusters) {
        const cx = ox + cl.cx * dw;
        const cy = oy + cl.cy * dh;
        const r = Math.max(12, cl.r * dw);
        ctx.beginPath();
        ctx.arc(cx, cy, r, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
      ctx.restore();
    }

    if (prefs.show_trails && overlay.tracks?.length) {
      ctx.save();
      ctx.lineWidth = 1.5;
      for (const tr of overlay.tracks) {
        if (!tr.trail || tr.trail.length < 2) continue;
        ctx.strokeStyle = tr.status === "critical" ? "rgba(255,77,77,0.8)" : tr.status === "warning" ? "rgba(255,193,7,0.8)" : "rgba(74,222,128,0.75)";
        ctx.beginPath();
        tr.trail.forEach(([tx, ty], idx) => {
          const x = ox + tx * dw;
          const y = oy + ty * dh;
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      }
      ctx.restore();
    }

    if (prefs.show_boxes && overlay.tracks?.length) {
      ctx.save();
      ctx.font = "600 10px ui-sans-serif, system-ui, sans-serif";
      for (const tr of overlay.tracks) {
        const [nx1, ny1, nx2, ny2] = tr.bbox;
        const x1 = ox + nx1 * dw;
        const y1 = oy + ny1 * dh;
        const w = Math.max(2, (nx2 - nx1) * dw);
        const h = Math.max(2, (ny2 - ny1) * dh);
        const color =
          tr.status === "critical" ? "#ff4d4d" : tr.status === "warning" ? "#fbbf24" : "#4ade80";

        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;

        if (prefs.box_shape === "ellipse") {
          ctx.beginPath();
          ctx.ellipse(x1 + w / 2, y1 + h / 2, w / 2, h / 2, 0, 0, Math.PI * 2);
          ctx.stroke();
        } else if (prefs.box_shape === "solid") {
          ctx.fillStyle = `${color}28`;
          ctx.fillRect(x1, y1, w, h);
          ctx.strokeRect(x1, y1, w, h);
        } else if (prefs.box_shape === "corners" || prefs.box_shape === "reticle") {
          const len = Math.max(4, Math.min(w, h) * 0.28);
          ctx.beginPath();
          ctx.moveTo(x1, y1 + len); ctx.lineTo(x1, y1); ctx.lineTo(x1 + len, y1);
          ctx.moveTo(x1 + w - len, y1); ctx.lineTo(x1 + w, y1); ctx.lineTo(x1 + w, y1 + len);
          ctx.moveTo(x1, y1 + h - len); ctx.lineTo(x1, y1 + h); ctx.lineTo(x1 + len, y1 + h);
          ctx.moveTo(x1 + w - len, y1 + h); ctx.lineTo(x1 + w, y1 + h); ctx.lineTo(x1 + w, y1 + h - len);
          ctx.stroke();
        } else {
          ctx.strokeRect(x1, y1, w, h);
        }

        if (!compact && w > 18) {
          const label = `#${tr.id}`;
          ctx.fillStyle = "rgba(0,0,0,0.6)";
          ctx.fillRect(x1, Math.max(0, y1 - 13), ctx.measureText(label).width + 6, 13);
          ctx.fillStyle = "#ffffff";
          ctx.fillText(label, x1 + 3, Math.max(10, y1 - 3));
        }
      }
      ctx.restore();
    }
  }, [overlay, prefs, active, loaded, compact, boxTick]);

  const retry = () => {
    setError(false);
    setWanted(true);
    setNonce(Date.now());
  };

  const toggleFullscreen = () => {
    if (isFull) {
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      setPseudoFull(false);
      return;
    }
    const el = frameRef.current;
    if (el?.requestFullscreen) {
      el.requestFullscreen()
        .then(() => (screen.orientation as unknown as { lock?: (o: string) => Promise<void> })?.lock?.("landscape").catch(() => {}))
        .catch(() => setPseudoFull(true));
    } else {
      setPseudoFull(true); // iPhone Safari: no element fullscreen API
    }
  };

  const count = countDisplay(stats);
  const chip = "rounded-lg bg-black/60 px-2 py-1 text-[11px] font-semibold text-white backdrop-blur-md";
  const ctrl =
    "grid h-11 w-11 place-items-center rounded-xl bg-black/55 text-white backdrop-blur-md transition hover:bg-black/75 sm:h-9 sm:w-9";

  return (
    <div
      ref={frameRef}
      className={cn(
        "relative w-full overflow-hidden bg-[#0B120E]",
        pseudoFull ? "fixed inset-0 z-[90] flex items-center" : "aspect-video",
        className
      )}
      style={pseudoFull ? { paddingTop: "env(safe-area-inset-top,0px)", paddingBottom: "env(safe-area-inset-bottom,0px)" } : undefined}
    >
      <div className={cn("relative w-full", pseudoFull ? "aspect-video max-h-full" : "h-full")}>
        {!ready || wanted === null ? (
          <div className="skeleton absolute inset-0 rounded-none !bg-[#16211A]" />
        ) : !online ? (
          <div className="absolute inset-0 flex flex-col items-center justify-center p-6 text-center">
            <WifiOff className="mb-2 h-6 w-6 text-[#A9C2AF]" />
            <p className="text-sm font-semibold text-white">{t("offline_title")}</p>
            {!compact && <p className="mt-1 max-w-sm text-xs text-[#A9C2AF]">{t("offline_desc")}</p>}
          </div>
        ) : error ? (
          <div className="absolute inset-0 flex flex-col items-center justify-center p-6 text-center">
            <span className="mb-3 grid h-11 w-11 place-items-center rounded-2xl bg-white/5 text-[#A9C2AF]">
              <VideoOff className="h-5 w-5" />
            </span>
            <p className="text-sm font-semibold text-white">{t("video_offline_title")}</p>
            {!compact && <p className="mt-1 max-w-sm text-xs text-[#A9C2AF]">{t("video_offline_desc")}</p>}
            <button onClick={retry} className="btn btn-sm mt-4 bg-white/10 text-white hover:bg-white/20">
              <RefreshCw className="h-3.5 w-3.5" />
              {t("video_retry")}
            </button>
          </div>
        ) : !active ? (
          // Stopped: no image request is open. Never shows a frozen frame as if live.
          <button
            onClick={() => setWanted(true)}
            className="absolute inset-0 flex flex-col items-center justify-center gap-2 p-6 text-center"
            aria-label={t("video_tap_to_start")}
          >
            <span className="grid h-14 w-14 place-items-center rounded-full bg-white/10 text-white ring-1 ring-white/20 transition hover:bg-white/20">
              <Play className="ml-0.5 h-6 w-6" />
            </span>
            <span className="text-sm font-semibold text-white">
              {hidden ? t("video_hidden_paused") : wanted ? t("video_paused") : t("video_tap_to_start")}
            </span>
            {!wanted && <span className="max-w-xs text-xs text-[#A9C2AF]">{t("video_data_note")}</span>}
          </button>
        ) : (
          <>
            {(!loaded || (prefs.show_boxes && overlay.tracks.length === 0)) && (
              <div className={cn("absolute inset-0 z-10 flex flex-col items-center justify-center gap-2", loaded && "bg-[#0B120E]/55 backdrop-blur-[2px]")}>
                <RefreshCw className="h-6 w-6 animate-spin text-[#A9C2AF]" aria-label={t("loading")} />
                <span className="text-xs font-medium text-[#C9DCCD]">{t("loading")}</span>
              </div>
            )}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              ref={imgRef}
              src={src}
              alt={t("video_panel_title")}
              onLoad={() => setLoaded(true)}
              onError={() => setError(true)}
              className="h-full w-full object-contain"
              decoding="async"
            />
            <canvas
              ref={canvasRef}
              className="pointer-events-none absolute inset-0 h-full w-full"
            />
          </>
        )}

        {/* HUD */}
        {ready && active && !error && (
          <div className="pointer-events-none absolute left-2 top-2 flex flex-wrap items-center gap-1.5 sm:left-3 sm:top-3">
            <span className={cn(chip, "inline-flex items-center gap-1.5")}>
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#ff4d4d]" />
              LIVE
            </span>
            <span className={cn(chip, "tabular")}>
              {num(Number(count.value))}
              {count.uncertainty !== null && <span className="opacity-70"> ± {num(count.uncertainty)}</span>} {t("metric_birds")}
            </span>
            {prefs.show_boxes && overlay.tracks.length === 0 && (
              <span className={cn(chip, "inline-flex items-center gap-1.5 text-[#C9DCCD]")}>
                <RefreshCw className="h-3 w-3 animate-spin" />
                {t("loading")}
              </span>
            )}
            {!compact && stats.is_enhanced && (
              <span className={cn(chip, "hidden items-center gap-1 text-[#9FD3FF] sm:inline-flex")}>
                <SlidersHorizontal className="h-3 w-3" />
                {t("video_enhanced")}
              </span>
            )}
          </div>
        )}

        {/* Controls */}
        {ready && online && !error && (wanted || isFull) && (
          <div className="absolute right-2 top-2 flex gap-1.5 sm:right-3 sm:top-3">
            {!compact && (
              <button
                onClick={() => setWanted((w) => !w)}
                className={ctrl}
                aria-label={wanted ? t("video_pause") : t("video_resume")}
                title={wanted ? t("video_pause") : t("video_resume")}
              >
                {wanted ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
              </button>
            )}
            {!compact && (
              <button onClick={toggleFullscreen} className={ctrl} aria-label={isFull ? t("video_exit_fullscreen") : t("video_fullscreen")} title={isFull ? t("video_exit_fullscreen") : t("video_fullscreen")}>
                {isFull ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
