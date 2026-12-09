#!/usr/bin/env python3
"""Extrai chamados Field Service do ServiceNow (task_sla) e gera dados_servicenow.enc.json
criptografado em PBKDF2-SHA256 + AES-256-CBC + HMAC-SHA256 para o GitHub Pages.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DEFAULT_URL = "https://unimedbhprd.service-now.com"
OUT_ENC = Path("dados_servicenow.enc.json")

TASK_SLA_FIELDS = [
    "task.number",
    "task.sys_class_name",
    "task.short_description",
    "task.state",
    "task.priority",
    "task.assignment_group",
    "task.assigned_to",
    "task.location",
    "task.opened_at",
    "task.sys_updated_on",
    "sla",
    "stage",
    "percentage",
    "has_breached",
    "planned_end_time",
    "business_time_left",
]


def _val(field_obj) -> str:
    if field_obj is None:
        return ""
    if isinstance(field_obj, dict):
        return str(field_obj.get("display_value") or field_obj.get("value") or "").strip()
    return str(field_obj).strip()


def _parse_pct(raw_pct: str) -> float:
    if not raw_pct:
        return 0.0
    cleaned = raw_pct.replace("%", "").replace(".", "").replace(",", ".").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _detect_type(number: str, sys_class: str) -> str:
    upper = number.upper()
    if upper.startswith("INC") or "incident" in sys_class.lower():
        return "Incidente (INC)"
    if upper.startswith("RITM") or "req_item" in sys_class.lower():
        return "Requisição (RITM)"
    if upper.startswith("SCTASK") or "sc_task" in sys_class.lower():
        return "Tarefa (SCTASK)"
    return sys_class or "Outro"


def _calc_age_days(opened_at: str, now: dt.datetime) -> int | None:
    if not opened_at:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(opened_at[:19], fmt)
            return max(0, (now - parsed).days)
        except ValueError:
            continue
    return None


def fetch_task_sla(base_url: str, username: str, password: str, group_filter: str = "Field") -> list[dict]:
    base_url = base_url.rstrip("/")
    sysparm_query = (
        f"active=true^task.active=true^task.assignment_group.active=true"
        f"^task.assignment_group.nameLIKE{group_filter}^task.assignment_group.name!=Field Redes - Telecom"
        f"^NQactive=true^task.active=true^task.assignment_group.active=true"
        f"^task.assignment_group.name=Suporte Funcional - Sete Lagoas"
        f"^ORDERBYDESCsys_updated_on"
    )
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
        "User-Agent": "OpenBot-GitHubActions-ServiceNow/1.0",
    }

    records: list[dict] = []
    offset = 0
    limit = 500
    while True:
        params = urllib.parse.urlencode(
            {
                "sysparm_query": sysparm_query,
                "sysparm_fields": ",".join(TASK_SLA_FIELDS),
                "sysparm_display_value": "true",
                "sysparm_limit": str(limit),
                "sysparm_offset": str(offset),
            }
        )
        url = f"{base_url}/api/now/table/task_sla?{params}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"Erro HTTP {exc.code} ao consultar ServiceNow: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Falha de rede ao acessar ServiceNow: {exc.reason}") from exc

        batch = payload.get("result", [])
        if not isinstance(batch, list):
            raise RuntimeError("Resposta inesperada da API do ServiceNow.")
        records.extend(batch)
        if len(batch) < limit:
            break
        offset += limit
    return records


def normalize_records(raw_records: list[dict]) -> dict:
    brt = dt.timezone(dt.timedelta(hours=-3))
    now_brt = dt.datetime.now(brt).replace(tzinfo=None)
    by_ticket: dict[str, dict] = {}

    for raw in raw_records:
        number = _val(raw.get("task.number"))
        if not number:
            continue
        pct = _parse_pct(_val(raw.get("percentage")))
        breached = _val(raw.get("has_breached")).lower() == "true"
        sys_class = _val(raw.get("task.sys_class_name"))
        opened_at = _val(raw.get("task.opened_at"))
        status = _val(raw.get("task.state")) or "Sem status"

        item = {
            "numero": number,
            "tipo": _detect_type(number, sys_class),
            "grupo": _val(raw.get("task.assignment_group")) or "Sem grupo",
            "responsavel": _val(raw.get("task.assigned_to")) or "Sem responsável",
            "status": status,
            "prioridade": _val(raw.get("task.priority")) or "Não informada",
            "unidade": _val(raw.get("task.location")) or "Não informada",
            "descricao": _val(raw.get("task.short_description")),
            "aberto_em": opened_at,
            "atualizado_em": _val(raw.get("task.sys_updated_on")),
            "sla_nome": _val(raw.get("sla")),
            "sla_estagio": _val(raw.get("stage")),
            "sla_percentual": pct,
            "sla_estourado": breached,
            "sla_vencimento": _val(raw.get("planned_end_time")),
            "sla_tempo_restante": _val(raw.get("business_time_left")),
            "dias_aberto": _calc_age_days(opened_at, now_brt),
        }

        existing = by_ticket.get(number)
        if existing is None or (item["sla_estourado"], item["sla_percentual"]) > (
            existing["sla_estourado"],
            existing["sla_percentual"],
        ):
            by_ticket[number] = item

    items = sorted(
        by_ticket.values(),
        key=lambda x: (not x["sla_estourado"], -x["sla_percentual"], x["numero"]),
    )

    closed_states = {"resolvido", "encerrado", "cancelado", "closed", "resolved"}
    open_items = [i for i in items if i["status"].strip().lower() not in closed_states]

    by_group_open = Counter(i["grupo"] for i in open_items)
    by_status = Counter(i["status"] for i in items)

    return {
        "metadata": {
            "gerado_em": now_brt.strftime("%d/%m/%Y %H:%M"),
            "modo": "PRODUCAO",
            "total_chamados_ativos": len(items),
            "em_aberto": len(open_items),
            "resolvidos_aguardando_fechamento": len(items) - len(open_items),
            "sla_estourado_em_aberto": sum(1 for i in open_items if i["sla_estourado"]),
            "sem_responsavel_em_aberto": sum(1 for i in open_items if i["responsavel"] == "Sem responsável"),
        },
        "resumo": {
            "por_grupo_em_aberto": [{"grupo": k, "quantidade": v} for k, v in by_group_open.most_common()],
            "por_status": [{"status": k, "quantidade": v} for k, v in by_status.most_common()],
        },
        "chamados": items,
    }


def encrypt_payload(plain_json: str, dash_user: str, dash_pass: str) -> str:
    salt = os.urandom(16)
    iv = os.urandom(16)
    iterations = 100000
    cred = f"{dash_user}:{dash_pass}".encode("utf-8")
    derived = hashlib.pbkdf2_hmac("sha256", cred, salt, iterations, dklen=64)
    aes_key, hmac_key = derived[:32], derived[32:]

    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain_json.encode("utf-8")) + padder.finalize()

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()

    mac = hmac.new(hmac_key, iv + ct, hashlib.sha256).digest()
    return json.dumps(
        {
            "v": 1,
            "iter": iterations,
            "salt": base64.b64encode(salt).decode("ascii"),
            "iv": base64.b64encode(iv).decode("ascii"),
            "hmac": base64.b64encode(mac).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        },
        separators=(",", ":"),
    )


def main() -> int:
    sn_url = os.getenv("SERVICENOW_URL", DEFAULT_URL).strip()
    sn_user = os.getenv("SERVICENOW_USER", "").strip()
    sn_pass = os.getenv("SERVICENOW_PASS", "").strip()
    dash_user = os.getenv("DASHBOARD_USER", "").strip()
    dash_pass = os.getenv("DASHBOARD_PASS", "").strip()

    if not all([sn_user, sn_pass, dash_user, dash_pass]):
        print("ERRO: Secrets SERVICENOW_USER, SERVICENOW_PASS, DASHBOARD_USER ou DASHBOARD_PASS ausentes.", file=sys.stderr)
        return 2

    raw = fetch_task_sla(sn_url, sn_user, sn_pass)
    data = normalize_records(raw)
    plain_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    enc_json = encrypt_payload(plain_json, dash_user, dash_pass)
    OUT_ENC.write_text(enc_json, encoding="utf-8")
    print(f"OK: {data['metadata']}")

    try:
        from alertas_servicenow import evaluate_and_send_alerts

        alert_summary = evaluate_and_send_alerts(data.get("chamados", []))
        print(f"ALERTAS: {json.dumps(alert_summary, ensure_ascii=False)}")
    except Exception as exc:
        print(f"AVISO_ALERTAS: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
