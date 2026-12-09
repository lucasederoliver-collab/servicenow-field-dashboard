#!/usr/bin/env python3
"""Motor de alertas de SLA (< 2h a cada 15 min; < 15 min a cada 5 min) sem consumo de tokens.

Suporta:
- Telegram (TELEGRAM_BOT_TOKEN + TELEGRAM_DEFAULT_CHAT_ID + tecnicos.json opcional)
- Microsoft Teams (TEAMS_WEBHOOK_URL)
- Modo simulacao (DRY_RUN) automatico quando nenhum canal estiver configurado.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

CLOSED_STATES = {"resolvido", "encerrado", "cancelado", "closed", "resolved"}
TIME_RE = re.compile(r"(\d+)\s*(Days?|Hours?|Minutes?|Seconds?)", re.IGNORECASE)


def parse_remaining_minutes(raw: str) -> float | None:
    """Converte '1 Hour 25 Minutes' ou '12 Minutes' em minutos restantes."""
    if not raw:
        return None
    matches = TIME_RE.findall(raw)
    if not matches:
        return None
    total_min = 0.0
    for num_str, unit in matches:
        val = int(num_str)
        u = unit.lower()
        if u.startswith("day"):
            total_min += val * 1440.0
        elif u.startswith("hour"):
            total_min += val * 60.0
        elif u.startswith("minute"):
            total_min += val
        elif u.startswith("second"):
            total_min += val / 60.0
    return total_min


def _load_json(path: Path, default):
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def _send_telegram(bot_token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Telegram HTTP {resp.status}")


def _send_teams(webhook_url: str, text: str) -> None:
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(webhook_url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Teams HTTP {resp.status}")


def format_alert_message(ticket: dict, rem_min: float, urgent: bool) -> str:
    prefix = "🚨 <b>URGENTE (&lt; 15 min)</b>" if urgent else "⏰ <b>ALERTA SLA (&lt; 2h)</b>"
    mins = max(0, int(round(rem_min)))
    grp = html.escape(" ".join(ticket.get("grupo", "").split()).replace("Field Fornec - ", ""))
    num = html.escape(str(ticket.get("numero", "")))
    tipo = html.escape(str(ticket.get("tipo", "")))
    resp = html.escape(str(ticket.get("responsavel", "")))
    rem_str = html.escape(str(ticket.get("sla_tempo_restante", "")))
    desc = html.escape(str(ticket.get("descricao", "")))
    return (
        f"{prefix}\n"
        f"<b>Chamado:</b> {num} ({tipo})\n"
        f"<b>Técnico:</b> {resp}\n"
        f"<b>Grupo:</b> {grp}\n"
        f"<b>SLA restante:</b> {rem_str} (~{mins} min)\n"
        f"<b>Descrição:</b> {desc}"
    )


def _normalize_group(name: str) -> str:
    return " ".join(str(name or "").split()).strip().lower()


def evaluate_and_send_alerts(
    chamados: list[dict],
    state_path: Path = Path("alertas_enviados.json"),
    contacts_path: Path = Path("tecnicos.json"),
    channels_path: Path = Path("canais_grupos.json"),
    now: dt.datetime | None = None,
) -> dict:
    """Avalia regras de 15 min (<2h) e 5 min (<15m) e envia alertas aos canais das unidades."""
    now = now or dt.datetime.now(dt.timezone.utc)
    state: dict = _load_json(state_path, {})
    contacts: dict = _load_json(contacts_path, {})
    raw_channels: dict = _load_json(channels_path, {})
    channels_map: dict[str, dict] = {_normalize_group(k): v for k, v in raw_channels.items()}

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_default = os.getenv("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
    teams_webhook = os.getenv("TEAMS_WEBHOOK_URL", "").strip()
    dry_run = not ((tg_token and (tg_default or contacts or channels_map)) or teams_webhook)

    active_keys = set()
    sent_count = 0
    urgent_count = 0
    candidate_count = 0

    for c in chamados:
        if c.get("status", "").strip().lower() in CLOSED_STATES:
            continue
        if c.get("sla_estagio") != "In progress":
            continue
        if c.get("sla_estourado"):
            continue

        rem_min = parse_remaining_minutes(c.get("sla_tempo_restante", ""))
        if rem_min is None or rem_min >= 120.0:
            continue

        candidate_count += 1
        num = c["numero"]
        active_keys.add(num)
        urgent = rem_min < 15.0
        if urgent:
            urgent_count += 1

        # Tolerancia de 1 min para evitar perder ciclo por jitter do cron
        cooldown_min = 4.0 if urgent else 14.0

        prev = state.get(num)
        should_send = False
        if prev is None:
            should_send = True
        else:
            last_dt = dt.datetime.fromisoformat(prev["ultimo_envio"])
            elapsed_min = (now - last_dt).total_seconds() / 60.0
            if elapsed_min >= cooldown_min:
                should_send = True

        if not should_send:
            continue

        msg = format_alert_message(c, rem_min, urgent)
        if dry_run:
            print(f"[DRY_RUN] {num} | rem={rem_min:.1f}m | urgent={urgent} | resp={c['responsavel']}")
        else:
            if tg_token:
                channel_info = channels_map.get(_normalize_group(c.get("grupo", "")), {})
                channel_chat_id = str(channel_info.get("chat_id") or "").strip()
                tech_chat_id = str(contacts.get(c["responsavel"], {}).get("telegram_chat_id") or "").strip()
                targets = []
                if channel_chat_id:
                    targets.append(channel_chat_id)
                elif tg_default:
                    targets.append(tg_default)
                if tech_chat_id and tech_chat_id not in targets:
                    targets.append(tech_chat_id)
                for target_chat_id in targets:
                    _send_telegram(tg_token, target_chat_id, msg)
            if teams_webhook:
                _send_teams(teams_webhook, msg)
            state[num] = {
                "ultimo_envio": now.isoformat(),
                "nivel": "urgente_5m" if urgent else "alerta_15m",
                "responsavel": c["responsavel"],
                "sla_restante": c["sla_tempo_restante"],
            }
            sent_count += 1

    # Limpa chamados que ja sairam da janela <2h ou foram resolvidos
    cleaned_state = {k: v for k, v in state.items() if k in active_keys}
    if not dry_run:
        state_path.write_text(json.dumps(cleaned_state, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "dry_run": dry_run,
        "candidatos_menor_2h": candidate_count,
        "urgentes_menor_15m": urgent_count,
        "enviados_agora": sent_count,
    }


if __name__ == "__main__":
    src = Path(os.getenv("SERVICENOW_JSON", r"C:\Users\trc6028201\OpenBot\Shared\servicenow\chamados_field_service.json"))
    data = json.loads(src.read_text(encoding="utf-8"))
    summary = evaluate_and_send_alerts(data.get("chamados", []))
    print("RESUMO_ALERTAS:", json.dumps(summary, ensure_ascii=False))
