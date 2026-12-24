import logging
import uuid
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("chickcheck.alerts.sms")

BANGLA_SEVERITY: Dict[str, str] = {
    "critical": "জরুরি",
    "warning": "সতর্কতা",
    "info": "তথ্য",
}

BANGLA_SPECIES: Dict[str, str] = {
    "chicken": "মুরগি",
    "duck": "হাঁস",
    "cow": "গরু",
    "sheep": "ভেড়া",
    "goat": "ছাগল",
}

BANGLA_RULE_MESSAGES: Dict[str, str] = {
    "prolonged_inactivity": "দীর্ঘক্ষণ নড়াচড়া বন্ধ রয়েছে (ঝিমুনি/অসুস্থতার লক্ষণ হতে পারে)।",
    "sudden_stop": "হঠাৎ চলাফেরা থেমে গেছে।",
    "fallen_posture": "অস্বাভাবিক বা পড়ে থাকা ভঙ্গি শনাক্ত হয়েছে।",
    "isolation": "দল থেকে আলাদা হয়ে পড়েছে।",
    "panic_movement": "খামারে হঠাৎ আতঙ্কিত বা দ্রুত ছোটাছুটি দেখা গেছে।",
    "crowding_huddling": "অতিরিক্ত ভিড় বা একসাথে গাদাগাদি (ঠান্ডা/তাপজনিত চাপ হতে পারে)।",
    "count_drop": "শনাক্তকৃত প্রাণীর সংখ্যা হঠাৎ কমে গেছে।",
    "low_flock_activity": "পুরো পালের সামগ্রিক নড়াচড়া স্বাভাবিকের চেয়ে কম।",
    "limping_gait": "হাঁটার গতিতে অস্থিরতা বা খোঁড়ানোর লক্ষণ দেখা গেছে।",
    "feeding_deviation": "খাবার বা পানির এলাকায় উপস্থিতি স্বাভাবিকের চেয়ে কম।",
    "test_notification": "খামার প্রহরী পরীক্ষামূলক বাংলা এসএমএস। আপনার এসএমএস সতর্কতা সঠিকভাবে কাজ করছে।",
}


def format_sms_message(
    alert_type: str,
    title: str,
    description: str,
    severity: str,
    species: str = "chicken",
    animal_id: Optional[int] = None,
    language: str = "bn",
) -> str:
    """Formats an alert into a concise Bangla (default) or English SMS message."""
    if (language or "bn").lower().strip() == "en":
        animal_part = f" (#{animal_id})" if animal_id is not None else ""
        return (
            f"[ChickCheck {severity.upper()}] {title}{animal_part}: "
            f"{description} - Verify condition in person."
        )

    sev_bn = BANGLA_SEVERITY.get(severity.lower(), "সতর্কতা")
    sp_bn = BANGLA_SPECIES.get(species.lower(), "পশুপাখি")
    rule_msg = BANGLA_RULE_MESSAGES.get(alert_type)
    id_part = f" (আইডি #{animal_id})" if animal_id is not None else ""

    if alert_type == "test_notification":
        return f"খামার প্রহরী [{sev_bn}]: {rule_msg}"

    body = rule_msg or title or description
    return f"খামার প্রহরী [{sev_bn}] ({sp_bn}{id_part}): {body} অনুগ্রহ করে সরেজমিনে পরীক্ষা করুন।"


def parse_recipients(sms_to: Optional[str]) -> List[str]:
    if not sms_to:
        return []
    return [num.strip() for num in sms_to.split(",") if num.strip()]


class SmsChannel:
    """
    Delivers Bangla (or English) SMS alerts to customer phone numbers.
    Supports: bulksmsbd, sslwireless, twilio, and custom JSON webhook gateways.
    """

    @classmethod
    async def send_alert(
        cls,
        provider: str,
        api_key: Optional[str],
        sender_id: Optional[str],
        to_numbers: str,
        message: str,
        api_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        recipients = parse_recipients(to_numbers)
        if not recipients:
            return {"success": False, "error": "Recipient phone number (SMS_TO) is missing."}

        prov = (provider or "bulksmsbd").lower().strip()
        if prov != "custom" and not api_key:
            return {"success": False, "error": f"SMS API key/token is missing for provider '{prov}'."}

        sent_to: List[str] = []
        errors: List[str] = []

        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                for number in recipients:
                    ok, err = await cls._send_single(
                        client=client,
                        provider=prov,
                        api_key=api_key or "",
                        sender_id=sender_id or "",
                        number=number,
                        message=message,
                        api_url=api_url,
                    )
                    if ok:
                        sent_to.append(number)
                    else:
                        errors.append(f"{number}: {err}")
        except Exception as e:
            logger.error(f"SMS dispatch failed: {e}")
            return {"success": False, "error": str(e)}

        if sent_to and not errors:
            logger.info(f"SMS sent via {prov} to {len(sent_to)} recipient(s).")
            return {"success": True, "provider": prov, "sent_count": len(sent_to)}
        if sent_to:
            return {
                "success": True,
                "provider": prov,
                "sent_count": len(sent_to),
                "partial_errors": errors,
            }
        return {"success": False, "provider": prov, "error": "; ".join(errors)}

    @classmethod
    async def _send_single(
        cls,
        client: httpx.AsyncClient,
        provider: str,
        api_key: str,
        sender_id: str,
        number: str,
        message: str,
        api_url: Optional[str],
    ) -> tuple[bool, Optional[str]]:
        if provider == "bulksmsbd":
            url = api_url or "https://bulksmsbd.net/api/smsapi"
            params = {
                "api_key": api_key,
                "type": "text",
                "number": number,
                "senderid": sender_id or "KhamarProhori",
                "message": message,
            }
            resp = await client.get(url, params=params)
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
            try:
                data = resp.json()
                code = data.get("response_code")
                if code in (202, "202", 200, "200") or data.get("success_message"):
                    return True, None
                return False, data.get("error_message") or resp.text[:160]
            except Exception:
                return True, None

        if provider == "sslwireless":
            url = api_url or "https://smsplus.sslwireless.com/api/v3/send-sms"
            payload = {
                "api_token": api_key,
                "sid": sender_id or "KHAMARPROHORI",
                "msisdn": number,
                "sms": message,
                "csms_id": uuid.uuid4().hex[:18],
            }
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
            try:
                data = resp.json()
                if str(data.get("status", "")).upper() == "SUCCESS" or data.get("status_code") == 200:
                    return True, None
                return False, data.get("error_message") or resp.text[:160]
            except Exception:
                return False, resp.text[:160]

        if provider == "twilio":
            if ":" not in api_key:
                return False, "Twilio API key must be formatted as ACCOUNT_SID:AUTH_TOKEN."
            account_sid, auth_token = api_key.split(":", 1)
            if not sender_id:
                return False, "Twilio sender phone number (SMS_SENDER_ID) is missing."
            url = api_url or f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
            resp = await client.post(
                url,
                auth=(account_sid, auth_token),
                data={"From": sender_id, "To": number, "Body": message},
            )
            if 200 <= resp.status_code < 300:
                return True, None
            return False, f"HTTP {resp.status_code}: {resp.text[:160]}"

        if provider == "custom":
            if not api_url:
                return False, "Custom SMS gateway URL (SMS_API_URL) is missing."
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            resp = await client.post(
                api_url,
                headers=headers,
                json={"to": number, "message": message, "sender_id": sender_id},
            )
            if 200 <= resp.status_code < 300:
                return True, None
            return False, f"HTTP {resp.status_code}: {resp.text[:160]}"

        return False, f"Unsupported SMS provider: {provider}"
