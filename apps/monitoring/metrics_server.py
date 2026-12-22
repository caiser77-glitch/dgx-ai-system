#!/usr/bin/env python3
# Created: 2026-07-05 by Antigravity AI
# Purpose: Micro responsive live web dashboard server for Aurum Live Monitoring (No Blinking, Low Memory)

import os
import sys
import json
import sqlite3
import time
import glob
import re
import shutil
import shlex
import subprocess
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
import urllib.request

# 경로 바인딩
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
PIPELINE_SCRIPT_DIR = PROJECT_ROOT / "005. 아톰-모하비-아우룸 협업 파이프라인" / "scripts"
if str(PIPELINE_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_SCRIPT_DIR))
from deployment_quality_gate import validate_draft_file
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
METADATA_DIR = PROCESSED_DIR / "metadata"
EVENT_QUEUE_DB = PROJECT_ROOT / "data" / "atom_watcher" / "atom_baseline.sqlite"
TOTAL_FILES = 94513
# 005 아톰-모하비-아우룸 협업 파이프라인 스테이징 루트 (아톰)
PIPELINE_ROOT = Path("/home/caiser77/AI_BASE")
EFFICIENCY_WORKER_STATE = PROCESSED_DIR / "efficiency_worker_state.json"
EFFICIENCY_INDEX_STATE = PROCESSED_DIR / "efficiency_index_state.json"
GATEWAY_STATE = Path("/home/caiser77/.hermes/profiles/aurum_slack/gateway_state.json")
VLLM_METRICS_URLS = ("http://127.0.0.1:8089/metrics", "http://127.0.0.1:8090/metrics")
_EFFICIENCY_PREVIOUS = {}

def get_gpu_status():
    try:
        res = subprocess.check_output(
            ["/usr/bin/nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw", "--format=csv,noheader,nounits"],
            encoding="utf-8"
        )
        parts = res.strip().split("\n")[0].split(", ")
        gpu_util = parts[0]
        mem_used = parts[1]
        mem_total = parts[2]
        temp = parts[3]
        power = parts[4]

        vram_str = "N/A"
        try:
            vram_str = f"{float(mem_used)/1024:.1f} GB / {float(mem_total)/1024:.1f} GB"
        except Exception:
            vram_str = f"{mem_used} / {mem_total}"

        return {
            "util": f"{gpu_util}%" if gpu_util != "[N/A]" else "N/A",
            "vram": vram_str,
            "temp": f"{temp}°C" if temp != "[N/A]" else "N/A",
            "power": f"{float(power):.1f} W" if power != "[N/A]" else "N/A",
        }
    except Exception:
        return {"util": "Offline", "vram": "Offline", "temp": "Offline", "power": "Offline"}

def get_cpu_temp():
    try:
        temps = []
        for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
            with open(path, "r") as f:
                val = int(f.read().strip())
                temps.append(val / 1000.0)
        if temps:
            return f"{max(temps):.1f}°C"
        return "N/A"
    except Exception:
        return "N/A"

def get_cpu_ram_status():
    try:
        import psutil
        cpu = f"{psutil.cpu_percent()}%"
        ram = f"{psutil.virtual_memory().percent}%"
        return cpu, ram
    except Exception:
        return "N/A", "N/A"


def _read_recent_json(path, max_age=900):
    try:
        if time.time() - path.stat().st_mtime > max_age:
            return {"state": "unknown", "reason": "stale"}
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "unknown", "reason": "missing"}


def get_efficiency_metrics():
    """Measure useful inference work instead of treating resident GPU kernels as work."""
    global _EFFICIENCY_PREVIOUS
    names = (
        "num_requests_running", "num_requests_waiting", "prompt_tokens_total",
        "generation_tokens_total", "request_success_total",
    )
    totals = {name: 0.0 for name in names}
    models = []
    reachable = 0
    pattern = re.compile(r"^vllm:(%s)\{([^}]*)\}\s+([-+0-9.eE]+)$" % "|".join(names))
    for url in VLLM_METRICS_URLS:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as response:
                body = response.read().decode("utf-8", errors="replace")
            reachable += 1
        except Exception:
            continue
        for line in body.splitlines():
            match = pattern.match(line)
            if not match:
                continue
            metric, labels, raw_value = match.groups()
            value = float(raw_value)
            totals[metric] += value
            model_match = re.search(r'model_name="([^"]+)"', labels)
            if model_match and model_match.group(1) not in models:
                models.append(model_match.group(1))

    now = time.monotonic()
    elapsed = now - _EFFICIENCY_PREVIOUS.get("time", now)
    generation_rate = 0.0
    prompt_rate = 0.0
    requests_per_minute = 0.0
    if _EFFICIENCY_PREVIOUS and elapsed > 0:
        generation_rate = max(0.0, totals["generation_tokens_total"] - _EFFICIENCY_PREVIOUS.get("generation", 0.0)) / elapsed
        prompt_rate = max(0.0, totals["prompt_tokens_total"] - _EFFICIENCY_PREVIOUS.get("prompt", 0.0)) / elapsed
        requests_per_minute = max(0.0, totals["request_success_total"] - _EFFICIENCY_PREVIOUS.get("requests", 0.0)) * 60.0 / elapsed
    _EFFICIENCY_PREVIOUS = {
        "time": now,
        "generation": totals["generation_tokens_total"],
        "prompt": totals["prompt_tokens_total"],
        "requests": totals["request_success_total"],
    }

    try:
        gateway = json.loads(GATEWAY_STATE.read_text(encoding="utf-8"))
        gateway_age = max(0.0, time.time() - GATEWAY_STATE.stat().st_mtime)
    except Exception:
        gateway = {}
        gateway_age = -1
    gateway_agents = max(0, int(gateway.get("active_agents") or 0)) if 0 <= gateway_age <= 180 else 0
    gateway_process = _proc_alive("hermes_cli.main --profile aurum_slack gateway run")
    gateway_runtime_state = "running" if gateway_process == "active" else "stopped"
    return {
        "generated_tokens_per_sec": round(generation_rate, 2),
        "prompt_tokens_per_sec": round(prompt_rate, 2),
        "completed_requests_per_min": round(requests_per_minute, 2),
        "running_requests": int(totals["num_requests_running"]),
        "waiting_requests": int(totals["num_requests_waiting"]),
        "metrics_endpoints": f"{reachable}/{len(VLLM_METRICS_URLS)}",
        "models": models,
        "gateway_state": gateway_runtime_state,
        "gateway_active_agents": gateway_agents,
        "gateway_state_age_seconds": round(gateway_age, 1) if gateway_age >= 0 else None,
        "batch_worker": _read_recent_json(EFFICIENCY_WORKER_STATE),
        "incremental_index": _read_recent_json(EFFICIENCY_INDEX_STATE),
        "event_queue": _event_queue_metrics(),
    }

def get_mac_status():
    metrics_path = PROCESSED_DIR / "metrics_mac.json"
    if metrics_path.exists():
        try:
            mtime = os.path.getmtime(metrics_path)
            if (time.time() - mtime) < 60:
                with open(metrics_path, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
    return {
        "cpu": "Offline",
        "ram": "Offline",
        "gpu": "Offline",
        "temp": "Offline",
        "ollama_status": "Offline",
        "workers": 0,
        "status": "Sleeping"
    }

# AI 요약 결과가 '미생성/실패' 인지 판정하기 위한 마커
# (예: "요약을 생성하지 못했습니다.", "Hermes binary not found locally.")
SUMMARY_FAIL_MARKERS = ("생성하지 못", "not found", "hermes binary")

# 틱당 상세 read 상한 (요약본이 늘어나도 서버가 멈추지 않도록 하는 성능 가드)
READ_CAP = 60000


def _is_ignored_history_path(*paths):
    """운영 이력에서 Git 저장소/시스템 산출물처럼 업무 파일이 아닌 항목을 숨긴다."""
    ignored_parts = {
        "#recycle", "@eadir", "@eaDir", "_AURUM_AI_PROCESSED",
        ".git", ".hg", ".svn", ".@__thumb", ".snapshot", "@recycle",
    }
    for raw in paths:
        if not raw:
            continue
        parts = Path(str(raw)).parts
        for part in parts:
            if part in ignored_parts or part.endswith(".git"):
                return True
    return False


def _summary_state(meta):
    """메타데이터 1건의 실제 파이프라인 상태를 판정한다.

    - 'extract_failed' : 텍스트 추출 자체가 실패 (status == failed)
    - 'pending'        : 추출/분류는 됐으나 AI 요약이 아직 생성되지 않음
    - 'failed'         : AI 요약을 시도했으나 실패 placeholder 만 존재
    - 'done'           : 유효한 AI 요약이 정상 생성됨
    """
    if meta.get("status") == "failed":
        return "extract_failed"
    classification_block = meta.get("ai_classification")
    # 최신 분류 파이프라인의 정상 요약을 먼저 본다. 구형 ai_summary가 실패
    # placeholder여도 분류 결과가 유효하면 실제 가공은 완료된 것이다.
    if isinstance(classification_block, dict):
        classification_summary = str(classification_block.get("summary") or "").strip()
        classification_low = classification_summary.lower()
        if classification_summary and not any(
            marker in classification_summary or marker in classification_low
            for marker in SUMMARY_FAIL_MARKERS
        ):
            return "done"

    summary_block = meta.get("ai_summary")
    if not summary_block and not classification_block:
        return "pending"

    block = summary_block if isinstance(summary_block, dict) and summary_block else classification_block
    summ = block.get("summary") if isinstance(block, dict) else None
    txt = " ".join(summ) if isinstance(summ, list) else str(summ or "")
    low = txt.lower()
    if not txt.strip() or any(m in txt or m in low for m in SUMMARY_FAIL_MARKERS):
        return "failed"
    return "done"


def _proc_alive(pat):
    """프로세스 존재로 서비스 생존 판정(systemctl --user 세션 의존 회피)."""
    try:
        r = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, timeout=3)
        return "active" if r.returncode == 0 else "stopped"
    except Exception:
        return "unknown"


def get_pipeline_status():
    """005 아톰-모하비-아우룸 협업 파이프라인의 실시간 작업 현황."""
    p = PIPELINE_ROOT

    def cnt(stage):
        try:
            return sum(1 for f in os.listdir(p / stage) if f.endswith(".summary.md"))
        except Exception:
            return 0

    corpus, overnight = 0, ""
    try:
        st = json.load(open(p / "overnight_status.json", encoding="utf-8"))
        corpus, overnight = st.get("corpus_docs", 0), st.get("updated", "")
    except Exception:
        pass
    try:
        nas = len({f.rsplit(".", 1)[0] for f in os.listdir(p / "NAS_Distribution") if "." in f})
    except Exception:
        nas = 0
    mac = {}
    try:
        f = p / "pipeline_mac_status.json"
        if time.time() - os.path.getmtime(f) < 900:
            mac = json.load(open(f, encoding="utf-8"))
    except Exception:
        pass
    hold = {}
    try:
        hf = p / "pipeline_hold_status.json"
        if time.time() - os.path.getmtime(hf) < 900:
            hold = json.load(open(hf, encoding="utf-8"))
    except Exception:
        pass
    return {
        "raw": cnt("01_raw_analyzed"),
        "drafting_atom": _drafting_count(),
        "review_pending": _review_pending_count(),
        "published": cnt("04_published"),
        "nas_deliverables": nas,
        "corpus_docs": corpus,
        "overnight_updated": overnight,
        "svc_engine": _proc_alive("pipeline_engine.py"),
        "svc_tracker": _proc_alive("track_pipeline_status.py"),
        "svc_deployer": _proc_alive("aurum_deployer.py"),
        "admin_pending": _review_pending_count(),
        "mac_admin_pending": mac.get("admin_pending", -1),
        # 사람 승인이 필요한 총 대기 = 아톰 review_pending + 맥 admin_pending(신선할 때만).
        # autofeeder 역압과 동일한 '총 승인대기' 개념(맥 stale 시 -1은 0으로 간주).
        "total_admin_pending": _review_pending_count() + (mac.get("admin_pending", 0) if mac.get("admin_pending", -1) > 0 else 0),
        "mac_drafting": mac.get("drafting", -1),
        "mac_launchd": mac.get("launchd", "unknown"),
        "mac_updated": mac.get("updated", ""),
        "mac_jobs": mac.get("jobs", []),
        "mac_history": mac.get("history", []),
        "mac_active_jobs": mac.get("active_jobs", []),
        "mac_idle_reason": mac.get("idle_reason", ""),
        "mac_last_action": mac.get("last_action", ""),
        "mac_available_slots": mac.get("available_slots", -1),
        "mac_hold_summary": hold.get("hold_summary", ""),
        "mac_gate_summary": hold.get("gate_summary", ""),
    }


def _event_queue_counts():
    counts = {"pending": 0, "processing": 0, "stale_processing": 0, "failed": 0}
    try:
        conn = sqlite3.connect(str(EVENT_QUEUE_DB))
        try:
            for status, count in conn.execute("SELECT status, COUNT(*) FROM event_queue GROUP BY status"):
                counts[str(status)] = int(count)
        finally:
            conn.close()
    except Exception:
        pass
    if counts.get("processing", 0) and _proc_alive("atom_event_queue_worker.py") != "active":
        counts["stale_processing"] = counts["processing"]
        counts["processing"] = 0
    return counts


def _event_queue_metrics():
    """Expose actionable queue states and separate infrastructure from extraction failures."""
    result = {
        "status": _event_queue_counts(),
        "failure_causes": {
            "nas_unavailable": 0,
            "timeout": 0,
            "model_or_api": 0,
            "other_extraction": 0,
            "confirmed_missing": 0,
        },
        "reconciled": {},
    }
    try:
        conn = sqlite3.connect(str(EVENT_QUEUE_DB))
        try:
            causes = {key: 0 for key in ("nas_unavailable", "timeout", "model_or_api", "other_extraction")}
            for (raw_error,) in conn.execute("SELECT last_error FROM event_queue WHERE status='failed'"):
                error = str(raw_error or "").lower()
                if (
                    error == "path no longer exists"
                    or error.startswith("path check error: [errno 19]")
                    or error.startswith("path check error: [errno 112]")
                ):
                    causes["nas_unavailable"] += 1
                elif "timeout" in error or "timed out" in error:
                    causes["timeout"] += 1
                elif any(token in error for token in ("model", "ollama", "vllm", "connection refused", "http")):
                    causes["model_or_api"] += 1
                else:
                    causes["other_extraction"] += 1
            causes["confirmed_missing"] = int(result["status"].get("quarantined_missing", 0))
            result["failure_causes"] = causes
            try:
                for reason, count in conn.execute(
                    "SELECT reason, COUNT(*) FROM event_queue_reconciliation_audit GROUP BY reason"
                ):
                    result["reconciled"][str(reason)] = int(count)
            except sqlite3.OperationalError:
                pass
        finally:
            conn.close()
    except Exception:
        pass
    return result


def _latest_stage_job(stage):
    stage_dir = _stage_dir(stage)
    if not stage_dir or not stage_dir.exists():
        return None
    paths = []
    for pattern in ("*.draft.md", "*.summary.md"):
        paths.extend(stage_dir.glob(pattern))
    if not paths:
        return None
    path = max(paths, key=lambda item: item.stat().st_mtime)
    try:
        return _pipeline_item(stage, path)
    except Exception:
        return {
            "job_id": _job_id_from_path(path),
            "title": path.name,
            "status": "",
            "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime)),
        }


def _activity_state(active, waiting):
    if active:
        return "active"
    if waiting:
        return "waiting"
    return "idle"


def get_active_vllm_containers():
    """005 파이프라인과 무관하게, 지금 이 순간 떠 있는 vLLM 컨테이너 이름 목록.

    sudo 없이 동작(caiser77이 docker 그룹에 속해 있어 `docker ps`는 그대로 호출 가능).
    """
    try:
        out = subprocess.run(
            ["docker", "ps", "--filter", "name=vllm", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=3,
        )
        return [n for n in out.stdout.strip().split("\n") if n]
    except Exception:
        return []


def build_ai_activity(pipeline, atom_gpu_util, mac_data=None, efficiency=None):
    """아톰·아우룸맥의 '지금 하는 일'을 표시한다.

    005 협업 파이프라인(NAS 전수조사 백필)은 2026-08-20 리밸런싱으로 중지되어
    그 신호(raw/drafting/mac_jobs 등)가 상시 0으로 고정될 수 있다. 그 상태를
    '유휴'로 오인 표시하지 않도록, 파이프라인 신호가 비어 있을 때는 실제 프로세스
    기반 신호(아톰 vLLM 컨테이너 GPU 사용, 아우룸맥 mac_metrics_daemon이 보고하는
    실행 중 Hermes 작업/로컬 추론)로 대체한다. 005 신호가 있으면 그쪽이 더
    구체적이므로 우선한다.
    """
    mac_data = mac_data or {}
    efficiency = efficiency or {}
    q = _event_queue_counts()
    raw = int(pipeline.get("raw") or 0)
    drafting = int(pipeline.get("drafting_atom") or 0)
    admin = int(pipeline.get("admin_pending") or 0)
    mac_admin = int(pipeline.get("mac_admin_pending") or 0)
    mac_drafting = int(pipeline.get("mac_drafting") or 0)
    gpu_num = 0.0
    try:
        gpu_num = float(str(atom_gpu_util).replace("%", ""))
    except Exception:
        pass

    pipeline_atom_busy = raw > 0 or q.get("processing", 0) > 0
    atom_latest = _latest_stage_job("raw") or _latest_stage_job("drafting") or _latest_stage_job("review")
    vllm_containers = get_active_vllm_containers()
    useful_inference = (
        int(efficiency.get("running_requests") or 0) > 0
        or float(efficiency.get("generated_tokens_per_sec") or 0) > 0.05
        or int(efficiency.get("gateway_active_agents") or 0) > 0
    )
    batch_state = (efficiency.get("batch_worker") or {}).get("state")
    index_state = (efficiency.get("incremental_index") or {}).get("state")
    atom_active = pipeline_atom_busy or useful_inference or batch_state == "running" or index_state == "running"
    paused_state = batch_state == "paused" or index_state == "paused"
    atom_waiting = admin > 0 or drafting > 0 or q.get("pending", 0) > 0 or q.get("stale_processing", 0) > 0 or paused_state
    if raw > 0:
        atom_task = "1차 요약 입력을 협업 파이프라인으로 넘기는 중"
        atom_title = atom_latest.get("title") if atom_latest else "신규 NAS 이벤트 감시"
        atom_next = "엔진이 02_drafting으로 전이 후 맥에 배정"
    elif q.get("processing", 0):
        atom_task = "NAS 신규/변경 이벤트 추출 처리 중"
        atom_title = atom_latest.get("title") if atom_latest else "신규 NAS 이벤트 감시"
        atom_next = "처리 완료 후 요약 산출물 생성"
    elif index_state == "running":
        atom_task = "변경 문서 증분 색인 중"
        atom_title = "FAISS 임베딩 재사용·갱신"
        atom_next = "대화 요청 발생 시 자동 일시정지"
    elif paused_state:
        paused_detail = efficiency.get("batch_worker") if batch_state == "paused" else efficiency.get("incremental_index")
        atom_task = "실시간 요청 우선으로 배치 작업 일시정지"
        atom_title = (paused_detail or {}).get("reason", "대화 처리 중")
        atom_next = "요청 종료 후 자동 재개"
    elif q.get("pending", 0):
        atom_task = "NAS 변경 이벤트 처리 대기"
        atom_title = f"대기 {q.get('pending', 0)}건"
        atom_next = "실시간 요청이 없으면 자동 처리"
    elif q.get("stale_processing", 0):
        atom_task = "과거 중단 상태 점검 필요"
        atom_title = f"처리 상태가 남은 이벤트 {q.get('stale_processing', 0)}건"
        atom_next = "산출물 대조 후 재처리 여부 결정"
    elif admin > 0:
        atom_task = "검토 완료본 승인 대기"
        atom_title = atom_latest.get("title") if atom_latest else "신규 NAS 이벤트 감시"
        atom_next = "승인 또는 거절 필요"
    elif drafting > 0:
        atom_task = "맥 작업 결과 동기화/후처리 대기"
        atom_title = atom_latest.get("title") if atom_latest else "신규 NAS 이벤트 감시"
        atom_next = "맥 상태 회수 또는 중복 아카이브"
    elif vllm_containers and useful_inference:
        atom_task = "vLLM 실제 추론 처리 중"
        atom_title = ", ".join(vllm_containers)
        atom_next = "-"
    else:
        atom_task = "신규 파일 감시 및 vLLM 대기"
        atom_title = "신규 NAS 이벤트 감시"
        atom_next = "신규 입력 발생 시 즉시 처리"

    mac_jobs = pipeline.get("mac_jobs") or []
    mac_job = next((j for j in mac_jobs if j.get("status") == "drafting"), None) or next((j for j in mac_jobs if j.get("status") in {"admin_pending", "review_pending", "reviewed"}), None)
    mac_live_status = mac_data.get("status") or ""
    mac_live_active_jobs = mac_data.get("active_jobs") or []
    mac_live_fresh = mac_live_status not in ("", "Offline", "Sleeping")
    mac_active = mac_drafting > 0 or bool(mac_live_active_jobs)
    mac_waiting = mac_admin > 0
    if mac_drafting > 0:
        mac_task = "모하비 초안 작성 또는 아우룸 검토 중"
        mac_title = (mac_job or {}).get("job_id") or "맥 큐 대기"
        mac_next = "완료 시 승인대기로 전환"
    elif mac_admin > 0:
        mac_task = "초안/검토 완료, 운영자 승인 대기"
        mac_title = (mac_job or {}).get("job_id") or "맥 큐 대기"
        mac_next = "대시보드 승인/거절 또는 아톰 회수"
    elif mac_live_fresh:
        # 005 파이프라인 신호가 비어 있어도, 맥이 실제로 하고 있는 일(다른 워처가
        # 던진 Hermes 작업, 로컬 MLX 추론 등)을 그대로 노출한다.
        mac_task = mac_live_status
        if mac_live_active_jobs:
            mac_title = ", ".join(
                j.get("job_id") or j.get("profile", "job") for j in mac_live_active_jobs
            )
        else:
            mac_title = "협업 파이프라인 외 작업" if mac_live_status != "대기" else "맥 큐 대기"
        mac_next = "-"
    else:
        mac_task = "작업 슬롯 대기"
        mac_title = "맥 큐 대기"
        mac_next = pipeline.get("mac_idle_reason") or "아톰 후보 발생 시 자동 배정"

    return {
        "atom": {
            "state": _activity_state(atom_active, atom_waiting),
            "headline": atom_task,
            "job": atom_title,
            "queue": f"이벤트 {q.get('pending', 0)} · 유실상태 {q.get('stale_processing', 0)} · raw {raw} · 처리중 {drafting} · 승인대기 {admin}",
            "next": atom_next,
        },
        "mac": {
            "state": _activity_state(mac_active, mac_waiting),
            "headline": mac_task,
            "job": mac_title,
            "queue": f"초안작성 {mac_drafting} · 승인대기 {mac_admin} · 여유슬롯 {pipeline.get('mac_available_slots', '-')}",
            "next": mac_next,
        }
    }


def get_lit_coverage():
    """법정보호종 문헌 커버리지(맥에서 동기화된 literature_coverage.json)."""
    path = PROCESSED_DIR / "literature_coverage.json"
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


def collect_metrics():
    catalogued = 0        # 텍스트 추출·분류가 끝나 카탈로그된 파일 수 (= metadata 파일 수)
    summary_done = 0      # AI 요약 정상 완료
    summary_failed = 0    # AI 요약 시도했으나 실패
    summary_pending = 0   # 실제 event_queue 처리 대기/진행
    summary_excluded = 0  # 추출 성공했지만 AI 요약 대상이 아닌 카메라 이미지 등
    extract_failed = 0    # 텍스트 추출 자체 실패
    recent_files_mac = []
    recent_files_atom = []

    if METADATA_DIR.exists():
        file_entries = []
        try:
            for entry in os.scandir(METADATA_DIR):
                if entry.is_file() and entry.name.endswith(".metadata.json"):
                    try:
                        stat = entry.stat()
                        file_entries.append((entry.path, entry.name, stat.st_size, stat.st_mtime))
                    except Exception:
                        pass
        except Exception:
            pass

        catalogued = len(file_entries)
        # ai_summary 블록이 붙으면 파일이 1KB를 넘는다. 과거에는 <1KB 파일을 전부
        # '요약 대기'로 표시했지만, 대다수는 추출 성공한 카메라 이미지로 요약 제외 대상이다.
        # 실제 처리 대기는 event_queue에서 읽고, 작은 완료 메타데이터는 별도 제외 수치로 표시한다.
        big_entries = [e for e in file_entries if e[2] >= 1024]
        summary_excluded = catalogued - len(big_entries)
        queue_counts = _event_queue_counts()
        summary_pending = int(queue_counts.get("pending", 0)) + int(queue_counts.get("processing", 0))

        if len(big_entries) <= READ_CAP:
            for path, _, _, _ in big_entries:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        state = _summary_state(json.load(f))
                except Exception:
                    state = "failed"
                if state == "done":
                    summary_done += 1
                elif state == "extract_failed":
                    extract_failed += 1
                else:
                    summary_failed += 1
        else:
            # 상세 read 상한 초과 시 요약본이 있으면 완료로 근사하여 성능을 보호한다.
            summary_done = len(big_entries)

        # 최근 이력: mtime 최신순 상위 150개만 열어 맥북/아톰 각각 10개 확보
        STATE_KR = {"done": "요약완료", "failed": "요약실패", "pending": "요약대기", "extract_failed": "추출실패"}
        file_entries.sort(key=lambda x: x[3], reverse=True)
        for path, name, file_size, mtime in file_entries[:150]:
            if len(recent_files_mac) >= 10 and len(recent_files_atom) >= 10:
                break
            try:
                with open(path, "r", encoding="utf-8") as file:
                    meta = json.load(file)
                state = _summary_state(meta)
                source_path = meta.get("source_path", "")
                outputs = meta.get("outputs", {})
                meta_path_str = outputs.get("metadata", "")
                if _is_ignored_history_path(source_path, meta_path_str):
                    continue
                classification = meta.get("ai_classification") or {}
                classified_taxon = classification.get("taxon_group")
                category = (
                    classified_taxon if classified_taxon not in {None, "", "미확정"} else None
                ) or classification.get("class_name") \
                    or classification.get("document_type") \
                    or (meta.get("ai_summary") or {}).get("category") \
                    or meta.get("category", "미정")

                status_label = STATE_KR.get(state, "요약대기")
                if file_size < 1024 and meta.get("status") == "success" and state == "pending":
                    status_label = "처리완료(요약제외)"
                item = {
                    "filename": meta.get("filename", meta.get("source_name", name.replace(".metadata.json", ""))),
                    "category": category,
                    "status": status_label,
                    "time": time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mtime))
                }

                # 경로 명세를 기반으로 로컬 맥북 가공 여부 필터링
                if "/Users/nams" in source_path or "/Users/nams" in meta_path_str:
                    if len(recent_files_mac) < 10:
                        recent_files_mac.append(item)
                else:
                    if len(recent_files_atom) < 10:
                        recent_files_atom.append(item)
            except Exception:
                pass

    # 진행률: 요약 제외 자료는 분모에서 빼고 실제 완료/실패/대기만 반영한다.
    # (기존엔 metadata 수 / 고정분모(94513) 라서 서버에서 210% 같은 값이 나왔다.)
    summary_total = summary_done + summary_failed + summary_pending
    summary_progress = round(min(summary_done / summary_total * 100, 100.0), 2) if summary_total else 100.0
    catalog_progress = round(min(catalogued / TOTAL_FILES * 100, 100.0), 2) if TOTAL_FILES else 0.0

    cpu_val, ram_val = get_cpu_ram_status()
    gpu_info = get_gpu_status()
    mac_data = get_mac_status()
    pipeline_data = get_pipeline_status()
    # 맥북이 직접 기록·동기화한 가공 이력을 우선한다. 기존 Atom 메타데이터
    # 경로 판별은 과거 자료를 위한 fallback으로만 유지한다.
    mac_history = pipeline_data.get("mac_history", [])
    if isinstance(mac_history, list) and mac_history:
        recent_files_mac = mac_history[:10]
    efficiency = get_efficiency_metrics()
    ai_activity = build_ai_activity(pipeline_data, gpu_info["util"], mac_data, efficiency)

    return {
        "catalogued": catalogued,
        "summary_done": summary_done,
        "summary_failed": summary_failed,
        "summary_pending": summary_pending,
        "summary_excluded": summary_excluded,
        "extract_failed": extract_failed,
        "summary_progress": summary_progress,
        "catalog_progress": catalog_progress,
        "total_target": TOTAL_FILES,
        "atom": {
            "cpu": cpu_val,
            "ram": ram_val,
            "temp": get_cpu_temp(),
            "gpu_util": gpu_info["util"],
            "gpu_vram": gpu_info["vram"],
            "gpu_temp": gpu_info["temp"],
            "gpu_power": gpu_info["power"],
        },
        "mac": {
            "cpu": mac_data.get("cpu", "Offline"),
            "ram": mac_data.get("ram", "Offline"),
            "gpu": mac_data.get("gpu", "Offline"),
            "temp": mac_data.get("temp", "Offline"),
            "status": mac_data.get("status", "Offline"),
            "ollama": mac_data.get("ollama_status", "Offline"),
            "workers": mac_data.get("workers", 0)
        },
        "recent_files_mac": recent_files_mac,
        "recent_files_atom": recent_files_atom,
        "pipeline": pipeline_data,
        "ai_activity": ai_activity,
        "efficiency": efficiency,
        "literature": get_lit_coverage()
    }

# 전역 캐시 딕셔너리 및 동기화 락
import threading
cached_data = {
    "catalogued": 0, "summary_done": 0, "summary_failed": 0, "summary_pending": 0, "summary_excluded": 0, "extract_failed": 0,
    "summary_progress": 0.0, "catalog_progress": 0.0, "total_target": TOTAL_FILES,
    "atom": {"cpu": "N/A", "ram": "N/A", "temp": "N/A", "gpu_util": "N/A", "gpu_vram": "N/A", "gpu_temp": "N/A", "gpu_power": "N/A"},
    "mac": {"cpu": "Offline", "ram": "Offline", "gpu": "Offline", "temp": "Offline", "status": "Offline", "ollama": "Offline", "workers": 0},
    "recent_files_mac": [], "recent_files_atom": [],
    "efficiency": {"generated_tokens_per_sec": 0.0, "prompt_tokens_per_sec": 0.0, "completed_requests_per_min": 0.0, "running_requests": 0, "waiting_requests": 0, "metrics_endpoints": "0/2", "gateway_state": "unknown", "gateway_active_agents": 0, "batch_worker": {"state": "unknown"}, "incremental_index": {"state": "unknown"}, "event_queue": {"status": {}, "failure_causes": {}, "reconciled": {}}},
    "ai_activity": {"atom": {"state": "idle", "headline": "대기", "job": "-", "queue": "-", "next": "-"}, "mac": {"state": "idle", "headline": "대기", "job": "-", "queue": "-", "next": "-"}},
    "pipeline": {"raw": 0, "drafting_atom": 0, "review_pending": 0, "published": 0, "nas_deliverables": 0,
                 "corpus_docs": 0, "overnight_updated": "", "svc_engine": "unknown", "svc_tracker": "unknown",
                 "svc_deployer": "unknown", "admin_pending": 0, "mac_admin_pending": -1, "total_admin_pending": 0, "mac_drafting": -1, "mac_launchd": "unknown", "mac_updated": "",
                 "mac_jobs": [], "mac_history": [], "mac_active_jobs": [], "mac_idle_reason": "", "mac_last_action": "", "mac_available_slots": -1}
}

def cache_updater_loop():
    global cached_data
    print("[Cache Daemon Started] Background metrics collector running...", flush=True)
    while True:
        try:
            # 5초마다 넌블로킹 백그라운드 스캔 및 리소스 수집
            latest = collect_metrics()
            cached_data = latest
        except Exception as e:
            print(f"[Cache Daemon Error] {e}", file=sys.stderr, flush=True)
        time.sleep(5)

JOB_SUFFIXES = ("summary.md", "result.json", "draft.md")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAC_PIPELINE_SSH = os.environ.get("AURUM_MAC_SSH", "aurum-mac")
MAC_PIPELINE_ROOT = os.environ.get("MOHAVE_PIPELINE_ROOT", "/Users/nams/AI_BASE/AurumPipeline_mohave")
SYNCABLE_MAC_STATUSES = {"admin_pending", "review_pending", "reviewed"}
BALANCER_SCRIPT = PROJECT_ROOT / "005. 아톰-모하비-아우룸 협업 파이프라인" / "scripts" / "pipeline_balancer.py"


def _stage_dir(stage):
    mapping = {
        "raw": PIPELINE_ROOT / "01_raw_analyzed",
        "drafting": PIPELINE_ROOT / "02_drafting",
        "review": PIPELINE_ROOT / "03_review_pending",
        "published": PIPELINE_ROOT / "04_published",
        "error": PIPELINE_ROOT / "00_error_failed",
        "corpus": PIPELINE_ROOT / "clean_corpus",
    }
    return mapping.get(stage)


def _published_job_ids():
    published = _stage_dir("published")
    if not published or not published.exists():
        return set()
    ids = set()
    for path in published.glob("*.draft.md"):
        ids.add(_job_id_from_path(path))
    for path in published.glob("*.summary.md"):
        ids.add(_job_id_from_path(path))
    return ids


def _review_job_ids():
    review = _stage_dir("review")
    if not review or not review.exists():
        return set()
    ids = set()
    for path in list(review.glob("*.draft.md")) + list(review.glob("*.summary.md")):
        ids.add(_job_id_from_path(path))
    return ids


def _advanced_job_ids():
    return _published_job_ids() | _review_job_ids()


def _drafting_count():
    drafting = _stage_dir("drafting")
    advanced = _advanced_job_ids()
    if not drafting or not drafting.exists():
        return 0
    ids = set()
    for path in drafting.glob("*.summary.md"):
        job_id = _job_id_from_path(path)
        if job_id in advanced:
            continue
        draft = drafting / f"{job_id}.draft.md"
        if draft.exists():
            meta = _parse_frontmatter_text(_read_text_safe(draft, limit=1200))
            if meta.get("status", "drafting") != "drafting":
                continue
        ids.add(job_id)
    return len(ids)


def _review_pending_count():
    review = _stage_dir("review")
    published = _published_job_ids()
    if not review or not review.exists():
        return 0
    count = 0
    seen = set()
    for draft in review.glob("*.draft.md"):
        job_id = _job_id_from_path(draft)
        if job_id in seen or job_id in published:
            continue
        meta = _parse_frontmatter_text(_read_text_safe(draft, limit=1200))
        if meta.get("status", "") in {"admin_pending", "review_pending"}:
            seen.add(job_id)
            count += 1
    return count


def _read_text_safe(path, limit=1800):
    try:
        txt = Path(path).read_text(encoding="utf-8", errors="replace")
        return txt[:limit]
    except Exception:
        return ""


def _parse_frontmatter_text(content):
    meta = {}
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content or "", re.DOTALL)
    if not match:
        return meta
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta


def _write_frontmatter(path, updates):
    path = Path(path)
    content = path.read_text(encoding="utf-8", errors="replace")
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    meta = _parse_frontmatter_text(content)
    body = re.sub(r"^---\s*\n(.*?)\n---\s*\n", "", content, count=1, flags=re.DOTALL) if match else content
    meta.update(updates)
    fm = "---\n" + "\n".join(f"{k}: {v}" for k, v in meta.items()) + "\n---\n"
    path.write_text(fm + "\n" + body.lstrip("\n"), encoding="utf-8")


def _job_id_from_path(path):
    name = Path(path).name
    for suffix in (".draft.md", ".summary.md", ".result.json"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return Path(path).stem


def _job_files(stage_dir, job_id):
    paths = []
    for suffix in JOB_SUFFIXES:
        path = Path(stage_dir) / f"{job_id}.{suffix}"
        if path.exists():
            paths.append(path)
    return paths


def _infer_job_title(content, fallback):
    for line in (content or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- Project Name:"):
            value = stripped.split(":", 1)[1].strip()
            if value:
                return value
    for line in (content or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return title
    return fallback


def _mac_pending_jobs():
    script = r"""
import glob
import json
import os
import re
import sys

root = sys.argv[1]
jobs = []
for path in glob.glob(os.path.join(root, "02_drafting", "*.draft.md")):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(4096)
    except Exception:
        continue
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    meta = {}
    if match:
        for line in match.group(1).splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip('"').strip("'")
    if meta.get("status") in {"admin_pending", "review_pending", "reviewed"}:
        name = os.path.basename(path)
        jobs.append(name[:-len(".draft.md")])
print(json.dumps(jobs, ensure_ascii=False))
"""
    remote_cmd = "python3 -c " + shlex.quote(script) + " " + shlex.quote(MAC_PIPELINE_ROOT)
    result = subprocess.run(
        ["ssh", MAC_PIPELINE_SSH, remote_cmd],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "맥 승인대기 조회 실패").strip())
    jobs = json.loads(result.stdout or "[]")
    return [job for job in jobs if JOB_ID_RE.match(job or "")]


def sync_mac_pending_to_atom():
    published = _published_job_ids()
    jobs = [job for job in _mac_pending_jobs() if job not in published]
    review_dir = _stage_dir("review")
    review_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    for job_id in jobs:
        for suffix in JOB_SUFFIXES:
            remote = f"{MAC_PIPELINE_SSH}:{MAC_PIPELINE_ROOT}/02_drafting/{job_id}.{suffix}"
            result = subprocess.run(
                ["rsync", "-az", "--update", "--partial", remote, str(review_dir) + "/"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                copied.append(f"{job_id}.{suffix}")
            elif "No such file" not in (result.stderr or "") and "link_stat" not in (result.stderr or ""):
                raise RuntimeError((result.stderr or result.stdout or f"{job_id}.{suffix} 동기화 실패").strip())
    return {
        "ok": True,
        "action": "sync_mac_pending",
        "jobs": jobs,
        "copied": copied,
        "message": f"맥 승인대기 {len(jobs)}건을 아톰 승인대기함으로 회수했습니다.",
    }


def _pipeline_item(stage_name, draft_or_summary):
    path = Path(draft_or_summary)
    job_id = _job_id_from_path(path)
    draft = path.parent / f"{job_id}.draft.md"
    summary = path.parent / f"{job_id}.summary.md"
    result = path.parent / f"{job_id}.result.json"
    main = draft if draft.exists() else (summary if summary.exists() else path)
    content = _read_text_safe(main, limit=2200)
    meta = _parse_frontmatter_text(content)
    stat = main.stat()
    title = meta.get("project_name") or meta.get("source_file") or _infer_job_title(content, main.name)
    return {
        "job_id": job_id,
        "stage": stage_name,
        "title": title,
        "status": meta.get("status", ""),
        "assigned_agent": meta.get("assigned_agent", ""),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
        "files": {
            "draft": draft.name if draft.exists() else "",
            "summary": summary.name if summary.exists() else "",
            "result": result.name if result.exists() else "",
        },
        "preview": content[:1800],
        "actionable": stage_name == "review" and draft.exists(),
    }


def get_pipeline_items(kind, limit=80):
    items = []
    if kind == "published":
        dirs = [("published", _stage_dir("published"))]
    elif kind == "admin":
        dirs = [("review", _stage_dir("review"))]
    elif kind == "inflight":
        dirs = [("raw", _stage_dir("raw")), ("drafting", _stage_dir("drafting")), ("review", _stage_dir("review"))]
    elif kind == "corpus":
        corpus = _stage_dir("corpus")
        if corpus and corpus.exists():
            for path in sorted(corpus.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
                txt_path = path.with_suffix(".txt")
                stat = path.stat()
                items.append({
                    "job_id": path.stem,
                    "stage": "corpus",
                    "title": path.name,
                    "status": "clean_corpus",
                    "assigned_agent": "",
                    "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                    "files": {"json": path.name, "text": txt_path.name if txt_path.exists() else ""},
                    "preview": _read_text_safe(txt_path if txt_path.exists() else path, limit=1800),
                    "actionable": False,
                })
        return {"kind": kind, "items": items, "local_count": len(items), "mac_admin_pending": cached_data.get("pipeline", {}).get("mac_admin_pending", -1)}
    else:
        dirs = []

    seen = set()
    for stage_name, directory in dirs:
        if not directory or not directory.exists():
            continue
        candidates = list(directory.glob("*.draft.md")) + list(directory.glob("*.summary.md"))
        for path in sorted(candidates, key=lambda x: x.stat().st_mtime, reverse=True):
            job_id = _job_id_from_path(path)
            key = (stage_name, job_id)
            if key in seen:
                continue
            seen.add(key)
            item = _pipeline_item(stage_name, path)
            if kind == "admin":
                if item["job_id"] in _published_job_ids():
                    continue
                if item.get("status") not in {"admin_pending", "review_pending"}:
                    continue
            elif kind == "inflight":
                if stage_name in {"raw", "drafting"} and item["job_id"] in _advanced_job_ids():
                    continue
                if stage_name == "review" and item["job_id"] in _published_job_ids():
                    continue
            elif stage_name == "review" and item["job_id"] in _published_job_ids():
                continue
            items.append(item)
            if len(items) >= limit:
                break
    return {"kind": kind, "items": items, "local_count": len(items), "mac_admin_pending": cached_data.get("pipeline", {}).get("mac_admin_pending", -1)}


def run_pipeline_balancer():
    result = subprocess.run(
        [sys.executable, str(BALANCER_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "맥 작업 배정 점검 실패").strip())
    payload = json.loads(result.stdout or "{}")
    payload["message"] = (
        f"판단: {payload.get('decision', 'unknown')} · "
        f"아톰 여유 {payload.get('atom_pressure', {}).get('available_gib', '?')}GiB · "
        f"PSI {payload.get('atom_pressure', {}).get('psi_some_avg60', '?')} · "
        f"후보 {len(payload.get('candidate_jobs', []))}건 · "
        f"선택 {len(payload.get('selected_jobs', []))}건"
    )
    return payload


def apply_pipeline_action(job_id, action):
    if action == "sync_mac_pending":
        return sync_mac_pending_to_atom()
    if action == "balance_mac_work":
        return run_pipeline_balancer()
    if not JOB_ID_RE.match(job_id or ""):
        raise ValueError("잘못된 작업 ID입니다.")
    if action not in {"approve", "reject"}:
        raise ValueError("지원하지 않는 액션입니다.")
    review_dir = _stage_dir("review")
    error_dir = _stage_dir("error")
    draft = review_dir / f"{job_id}.draft.md"
    if not draft.exists():
        raise FileNotFoundError(f"승인대기 draft를 찾을 수 없습니다: {job_id}")
    if action == "approve":
        gate = validate_draft_file(draft)
        if not gate["ok"]:
            raise ValueError("품질 게이트 차단: " + " | ".join(gate["reasons"]))
        _write_frontmatter(draft, {"status": "reviewed", "assigned_agent": "Aurum"})
        return {"ok": True, "job_id": job_id, "action": action, "message": "승인했습니다. 배포기가 reviewed 문서를 배포합니다."}
    _write_frontmatter(draft, {"status": "rejected", "assigned_agent": "Aurum"})
    error_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    for src in _job_files(review_dir, job_id):
        dst = error_dir / src.name
        if dst.exists():
            dst = error_dir / f"{int(time.time())}.{src.name}"
        shutil.move(str(src), str(dst))
        moved.append(dst.name)
    return {"ok": True, "job_id": job_id, "action": action, "message": "거절했습니다. 관련 파일을 오류 보관함으로 이동했습니다.", "moved": moved}

class LiveMonitorHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass # 로그 출력 억제하여 디스크 I/O 절약

    def _send_json(self, payload, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/metrics":
            try:
                self._send_json(cached_data)
            except (ConnectionError, BrokenPipeError):
                pass # 브라우저 중도 이탈로 인한 BrokenPipeError 예방 (서버 멈춤 완전 차단)
            except Exception as e:
                print(f"[API Response Error] {e}", file=sys.stderr)
        elif parsed.path == "/api/pipeline":
            try:
                qs = parse_qs(parsed.query)
                kind = qs.get("kind", ["admin"])[0]
                self._send_json(get_pipeline_items(kind))
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
        elif parsed.path == "/" or parsed.path == "/index.html":
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(HTML_TEMPLATE.encode("utf-8"))
            except (ConnectionError, BrokenPipeError):
                pass
            except Exception as e:
                print(f"[API HTML Error] {e}", file=sys.stderr)
        else:
            try:
                self.send_error(404)
            except Exception:
                pass

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/pipeline/action":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(body)
            result = apply_pipeline_action(payload.get("job_id", ""), payload.get("action", ""))
            self._send_json(result)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, status=400)

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Aurum Live Dashboard</title>
    <style>
        :root {
            --bg-color: #05070a;
            --surface: #1b222c;
            --surface-2: #242d39;
            --surface-3: #303b49;
            --border-color: #465365;
            --border-strong: #6b7a90;
            --accent-blue: #7bc7ff;
            --accent-green: #7ee39a;
            --accent-red: #ff8585;
            --accent-amber: #ffd166;
            --text-main: #f7fbff;
            --text-sub: #c0cad6;
            --text-muted: #8d9aaa;
            --shadow: 0 12px 28px rgba(0, 0, 0, 0.38);
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            background-color: var(--bg-color);
            color: var(--text-main);
            padding: 12px 14px;
            overflow-x: hidden;
            line-height: 1.45;
        }

        body::before {
            content: "";
            position: fixed;
            inset: 0;
            z-index: -2;
            background:
                linear-gradient(rgba(255,255,255,0.03) 1px, transparent 1px),
                linear-gradient(90deg, rgba(255,255,255,0.024) 1px, transparent 1px);
            background-size: 36px 36px;
            mask-image: linear-gradient(to bottom, rgba(0,0,0,0.9), rgba(0,0,0,0.2));
        }

        #particle-canvas {
            display: none;
        }

        .header,
        .metric-grid,
        .progress-section,
        .summary-layout,
        .content-layout {
            max-width: 1760px;
            margin-left: auto;
            margin-right: auto;
        }

        .header {
            display: flex;
            justify-content: space-between;
            align-items: flex-end;
            gap: 14px;
            margin-bottom: 8px;
            border-bottom: 1px solid var(--border-color);
            padding: 6px 0 14px;
        }

        .header-title h1 {
            font-size: clamp(1.15rem, 1.6vw, 1.55rem);
            font-weight: 700;
            color: var(--text-main);
            letter-spacing: 0;
        }

        .header-title p {
            font-size: 0.72rem;
            color: var(--text-sub);
            margin-top: 4px;
        }

        .live-badge {
            flex: 0 0 auto;
            background: rgba(126, 227, 154, 0.16);
            color: var(--accent-green);
            padding: 7px 10px;
            border-radius: 6px;
            font-size: 0.72rem;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 6px;
            border: 1px solid rgba(126, 227, 154, 0.52);
        }

        .header-actions {
            display: flex;
            flex-direction: column;
            align-items: flex-end;
            gap: 7px;
        }

        .live-dot {
            width: 8px;
            height: 8px;
            background-color: var(--accent-green);
            border-radius: 50%;
            animation: pulse 1.5s infinite;
        }

        .sync-meta {
            color: var(--text-muted);
            font-size: 0.76rem;
            font-variant-numeric: tabular-nums;
            white-space: nowrap;
        }

        .sync-meta.is-error {
            color: var(--accent-red);
        }

        .service-row {
            margin-top: 8px;
            display: grid;
            grid-template-columns: 1fr;
            gap: 5px;
            color: var(--text-sub);
            font-size: 0.76rem;
            min-width: 0;
        }

        .service-row span {
            min-width: 0;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .ai-activity {
            max-width: 1760px;
            margin: 0 auto 10px;
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 10px;
        }

        .ai-card {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 10px 12px;
            box-shadow: var(--shadow);
            min-width: 0;
        }

        .ai-card.is-active {
            border-color: rgba(126, 227, 154, 0.58);
            background: linear-gradient(180deg, rgba(126, 227, 154, 0.12), var(--surface));
        }

        .ai-card.is-waiting {
            border-color: rgba(255, 209, 102, 0.58);
            background: linear-gradient(180deg, rgba(255, 209, 102, 0.12), var(--surface));
        }

        .ai-card-header {
            display: flex;
            justify-content: space-between;
            gap: 10px;
            align-items: center;
            margin-bottom: 8px;
            font-size: 0.8rem;
            font-weight: 700;
        }

        .ai-state {
            flex: 0 0 auto;
            border: 1px solid var(--border-color);
            border-radius: 999px;
            padding: 3px 8px;
            color: var(--text-sub);
            font-size: 0.68rem;
            font-weight: 700;
        }

        .ai-card.is-active .ai-state { color: var(--accent-green); border-color: rgba(126, 227, 154, 0.5); }
        .ai-card.is-waiting .ai-state { color: var(--accent-amber); border-color: rgba(255, 209, 102, 0.5); }

        .ai-task {
            color: var(--text-main);
            font-size: 0.9rem;
            font-weight: 700;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .ai-meta {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 6px 12px;
            margin-top: 8px;
            color: var(--text-sub);
            font-size: 0.73rem;
        }

        .ai-meta div {
            min-width: 0;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        @keyframes pulse {
            0% { transform: scale(0.9); opacity: 0.5; }
            50% { transform: scale(1.2); opacity: 1; }
            100% { transform: scale(0.9); opacity: 0.5; }
        }

        .summary-layout {
            display: grid;
            grid-template-columns: minmax(0, 1.35fr) minmax(340px, 0.85fr);
            gap: 10px;
            max-width: 1760px;
            margin: 0 auto 10px;
            align-items: stretch;
        }

        .summary-main,
        .pipeline-panel {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 12px;
            box-shadow: var(--shadow);
        }

        .metric-grid {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 8px;
            margin-bottom: 8px;
        }

        .metric-card {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 10px 12px;
            text-align: left;
            box-shadow: var(--shadow);
        }

        .metric-card:hover {
            border-color: var(--border-strong);
        }

        .metric-value {
            font-size: clamp(1.18rem, 1.7vw, 1.55rem);
            line-height: 1.05;
            font-weight: 700;
            color: var(--accent-blue);
            margin-bottom: 3px;
            font-variant-numeric: tabular-nums;
        }

        .metric-label {
            font-size: 0.72rem;
            color: var(--text-sub);
            letter-spacing: 0;
        }

        .progress-section {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 12px;
            margin-bottom: 8px;
        }

        .progress-info {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 16px;
            margin-bottom: 8px;
        }

        .progress-title {
            font-weight: 600;
            font-size: 0.95rem;
        }

        .progress-percentage {
            font-weight: 700;
            color: var(--accent-blue);
            font-size: 0.92rem;
            font-variant-numeric: tabular-nums;
        }

        .progress-bar-bg {
            background: #121821;
            height: 8px;
            border-radius: 999px;
            overflow: hidden;
            border: 1px solid var(--border-color);
        }

        .progress-bar-fill {
            background: linear-gradient(90deg, var(--accent-blue), var(--accent-green));
            height: 100%;
            width: 0%;
            border-radius: 999px;
            transition: width 0.8s cubic-bezier(0.4, 0, 0.2, 1);
        }

        .content-layout {
            display: grid;
            grid-template-columns: minmax(360px, 0.85fr) minmax(420px, 1.15fr) minmax(420px, 1.15fr);
            gap: 10px;
            align-items: stretch;
        }

        .panel-title {
            font-size: 0.95rem;
            font-weight: 600;
            margin-bottom: 8px;
            display: flex;
            align-items: center;
            gap: 8px;
            color: var(--text-main);
            border-left: 3px solid var(--accent-blue);
            padding-left: 9px;
        }

        .hw-section {
            display: flex;
            flex-direction: column;
            gap: 10px;
        }

        .hw-card {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 8px;
            box-shadow: var(--shadow);
        }

        .hw-card-header {
            font-weight: 700;
            font-size: 0.72rem;
            margin-bottom: 8px;
            color: var(--text-main);
            border-bottom: 1px solid var(--border-color);
            padding-bottom: 9px;
            display: flex;
            justify-content: space-between;
            gap: 10px;
            align-items: center;
        }

        .hw-grid {
            display: grid;
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 8px;
        }

        .hw-metric {
            background: var(--surface-2);
            border: 1px solid var(--border-color);
            border-radius: 6px;
            padding: 8px;
            min-width: 0;
            transition: border-color 0.2s ease, background 0.2s ease;
        }

        .hw-metric.is-normal,
        .metric-card.is-normal {
            border-color: rgba(126, 227, 154, 0.54);
            background: linear-gradient(180deg, rgba(126, 227, 154, 0.14), var(--surface-2));
        }

        .hw-metric.is-warn,
        .metric-card.is-warn {
            border-color: rgba(255, 209, 102, 0.62);
            background: linear-gradient(180deg, rgba(255, 209, 102, 0.16), var(--surface-2));
        }

        .hw-metric.is-critical,
        .metric-card.is-critical {
            border-color: rgba(255, 133, 133, 0.68);
            background: linear-gradient(180deg, rgba(255, 133, 133, 0.18), var(--surface-2));
        }

        .hw-metric.is-offline,
        .metric-card.is-offline {
            border-color: rgba(192, 202, 214, 0.32);
            background: linear-gradient(180deg, rgba(192, 202, 214, 0.08), var(--surface-2));
            opacity: 0.82;
        }

        .hw-metric-value {
            font-size: 0.92rem;
            font-weight: 600;
            color: var(--text-main);
            margin-top: 4px;
            min-height: 1.45em;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            font-variant-numeric: tabular-nums;
        }

        .hw-metric-label {
            font-size: 0.72rem;
            color: var(--text-sub);
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .history-section {
            background: var(--surface);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 8px;
            display: flex;
            flex-direction: column;
            height: 100%;
            min-height: 370px;
            box-shadow: var(--shadow);
        }

        .table-container {
            flex-grow: 1;
            overflow-y: auto;
            overflow-x: auto;
            border: 1px solid var(--border-color);
            border-radius: 6px;
            background: #121821;
        }

        table {
            width: 100%;
            border-collapse: collapse;
            text-align: left;
            font-size: 0.76rem;
        }

        th {
            color: var(--text-sub);
            font-weight: 600;
            padding: 7px 8px;
            border-bottom: 1px solid var(--border-color);
            background: var(--surface-3);
            position: sticky;
            top: 0;
            z-index: 1;
            white-space: nowrap;
        }

        td {
            padding: 7px 8px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.075);
            color: #dbe5ef;
            vertical-align: middle;
        }

        tr:hover td {
            background: rgba(123, 199, 255, 0.12);
            color: var(--text-main);
        }

        td:first-child {
            max-width: 260px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .badge {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            min-width: 64px;
            padding: 3px 7px;
            border-radius: 4px;
            font-size: 0.72rem;
            font-weight: 600;
            white-space: nowrap;
        }

        .badge-success {
            background: rgba(126, 227, 154, 0.16);
            color: var(--accent-green);
            border: 1px solid rgba(126, 227, 154, 0.40);
        }

        .badge-fail {
            background: rgba(255, 133, 133, 0.16);
            color: var(--accent-red);
            border: 1px solid rgba(255, 133, 133, 0.42);
        }

        .badge-pending {
            background: rgba(192, 202, 214, 0.14);
            color: var(--text-sub);
            border: 1px solid rgba(192, 202, 214, 0.34);
        }

        .pipeline-action {
            cursor: pointer;
        }

        .pipeline-action:hover {
            border-color: var(--accent-blue);
            background: linear-gradient(180deg, rgba(123, 199, 255, 0.14), var(--surface-2));
        }

        .modal-backdrop {
            position: fixed;
            inset: 0;
            z-index: 20;
            display: none;
            align-items: center;
            justify-content: center;
            padding: 18px;
            background: rgba(0, 0, 0, 0.62);
        }

        .modal-backdrop.is-open {
            display: flex;
        }

        .modal-panel {
            width: min(1120px, 96vw);
            max-height: 86vh;
            display: grid;
            grid-template-rows: auto minmax(0, 1fr);
            background: var(--surface);
            border: 1px solid var(--border-strong);
            border-radius: 8px;
            box-shadow: 0 22px 60px rgba(0,0,0,0.55);
            overflow: hidden;
        }

        .modal-header {
            display: flex;
            justify-content: space-between;
            gap: 12px;
            align-items: center;
            padding: 12px 14px;
            border-bottom: 1px solid var(--border-color);
        }

        .modal-title {
            font-weight: 700;
            font-size: 0.98rem;
        }

        .modal-close {
            border: 1px solid var(--border-color);
            background: var(--surface-2);
            color: var(--text-main);
            border-radius: 6px;
            padding: 6px 10px;
            cursor: pointer;
        }

        .modal-body {
            overflow: auto;
            padding: 12px;
        }

        .pipeline-list {
            display: grid;
            gap: 8px;
        }

        .pipeline-item {
            display: grid;
            grid-template-columns: minmax(0, 1fr) auto;
            gap: 12px;
            padding: 10px;
            border: 1px solid var(--border-color);
            border-radius: 6px;
            background: var(--surface-2);
        }

        .pipeline-item-title {
            font-weight: 700;
            margin-bottom: 4px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .pipeline-item-meta {
            color: var(--text-sub);
            font-size: 0.75rem;
            margin-bottom: 7px;
        }

        .pipeline-preview {
            max-height: 120px;
            overflow: auto;
            white-space: pre-wrap;
            color: #dbe5ef;
            font-size: 0.74rem;
            line-height: 1.45;
            background: #121821;
            border: 1px solid var(--border-color);
            border-radius: 6px;
            padding: 8px;
        }

        .pipeline-buttons {
            display: flex;
            flex-direction: column;
            gap: 7px;
            min-width: 74px;
        }

        .action-btn {
            border: 1px solid var(--border-color);
            border-radius: 6px;
            padding: 7px 9px;
            color: var(--text-main);
            background: var(--surface-3);
            cursor: pointer;
            font-weight: 700;
            font-size: 0.76rem;
        }

        .action-btn.approve {
            border-color: rgba(126, 227, 154, 0.58);
            color: var(--accent-green);
        }

        .action-btn.reject {
            border-color: rgba(255, 133, 133, 0.58);
            color: var(--accent-red);
        }

        .modal-note {
            color: var(--text-sub);
            font-size: 0.78rem;
            margin-bottom: 10px;
        }

        @media (max-width: 1280px) {
            .summary-layout,
            .content-layout {
                grid-template-columns: 1fr 1fr;
            }

            .hw-section {
                grid-column: 1 / -1;
            }

            .hw-card .hw-grid {
                grid-template-columns: repeat(6, minmax(0, 1fr));
            }
        }

        @media (max-width: 860px) {
            body {
                padding: 12px;
            }

            .header {
                align-items: flex-start;
                flex-direction: column;
            }

            .header-actions {
                align-items: flex-start;
            }

            .summary-layout,
            .content-layout,
            .ai-activity {
                grid-template-columns: 1fr;
            }

            .metric-grid {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }

            .hw-card .hw-grid,
            .hw-grid {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }

            .progress-info {
                align-items: flex-start;
                flex-direction: column;
                gap: 6px;
            }

            .ai-meta {
                grid-template-columns: 1fr;
            }

            .history-section {
                min-height: 360px;
            }
        }

        @media (max-width: 520px) {
            .metric-grid,
            .hw-card .hw-grid,
            .hw-grid {
                grid-template-columns: 1fr;
            }

            td:first-child {
                max-width: 180px;
            }
        }
    </style>
</head>
<body>
    <!-- 하이테크 실시간 별무리 파티클 배경 -->
    <canvas id="particle-canvas" style="position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: -1; pointer-events: none; opacity: 0.35;"></canvas>

    <div class="header">
        <div class="header-title">
            <h1>⚕ 아우룸 AI 실시간 관제 시스템 (Aurum Live Monitor)</h1>
            <p>1차 전수조사 진행률 및 시스템 자원 실시간 모니터링 (No Blinking, Low Memory)</p>
        </div>
        <div class="header-actions">
            <div class="live-badge">
                <div class="live-dot"></div>
                <span>LIVE (5s Refresh)</span>
            </div>
            <div class="sync-meta" id="last-sync">동기화 대기</div>
        </div>
    </div>

    <div class="summary-layout">
        <div class="summary-main">
            <!-- 진행 지표 카드 그리드 -->
            <div class="metric-grid">
                <div class="metric-card">
                    <div class="metric-value" id="val-processed">0</div>
                    <div class="metric-label">카탈로그 완료</div>
                </div>
                <div class="metric-card">
                    <div class="metric-value" style="color: var(--accent-green);" id="val-success">0</div>
                    <div class="metric-label">AI 요약 완료</div>
                </div>
                <div class="metric-card">
                    <div class="metric-value" style="color: var(--accent-red);" id="val-failed">0</div>
                    <div class="metric-label">요약 실패</div>
                </div>
                <div class="metric-card">
                    <div class="metric-value" style="color: #dbe5ef;" id="val-remaining">0</div>
                    <div class="metric-label">실제 처리 대기</div>
                </div>
            </div>

            <!-- 진행 바 세션 -->
            <div class="progress-info">
                <div class="progress-title">AI 요약 진행률 <span style="color: var(--text-sub); font-weight: 400; font-size: 0.78rem;" id="catalog-info"></span></div>
                <div class="progress-percentage" id="progress-text">0%</div>
            </div>
            <div class="progress-bar-bg">
                <div class="progress-bar-fill" id="progress-bar"></div>
            </div>
        </div>

        <!-- 005 아톰·아우룸맥 협업 파이프라인 현황 -->
        <div class="pipeline-panel">
            <div class="progress-info">
                <div class="progress-title">🔄 협업 파이프라인
                    <span style="color: var(--text-sub); font-weight: 400; font-size: 0.76rem;" id="pipe-updated"></span>
                </div>
            </div>
            <div class="hw-grid">
                <div class="hw-metric pipeline-action" data-pipeline-kind="published">
                    <div class="hw-metric-label">배포 완료</div>
                    <div class="hw-metric-value" id="pipe-published" style="color: var(--accent-green);">-</div>
                </div>
                <div class="hw-metric pipeline-action" data-pipeline-kind="admin">
                    <div class="hw-metric-label">승인대기</div>
                    <div class="hw-metric-value" id="pipe-admin" style="color: var(--accent-amber);">-</div>
                    <div class="hw-metric-sub" id="pipe-admin-sub" style="font-size:0.62rem;color:var(--text-sub);line-height:1;"></div>
                </div>
                <div class="hw-metric pipeline-action" data-pipeline-kind="inflight">
                    <div class="hw-metric-label">처리중</div>
                    <div class="hw-metric-value" id="pipe-inflight">-</div>
                </div>
                <div class="hw-metric pipeline-action" data-pipeline-kind="corpus">
                    <div class="hw-metric-label">코퍼스</div>
                    <div class="hw-metric-value" id="pipe-corpus" style="color: var(--accent-blue);">-</div>
                </div>
            </div>
            <div class="service-row">
                <span>아톰: <span id="pipe-svc-atom">-</span></span>
                <span>아우룸맥: <span id="pipe-svc-mac">-</span></span>
            </div>
        </div>
    </div>

    <!-- 문헌 연구원: 법정보호종 문헌 커버리지 (2차 지식축적) -->
    <div class="progress-section">
        <div class="pipeline-panel">
            <div class="progress-info">
                <div class="progress-title">📚 법정보호종 문헌 커버리지
                    <span style="color: var(--text-sub); font-weight: 400; font-size: 0.76rem;">2차 지식축적</span>
                    <span style="color: var(--text-sub); font-weight: 400; font-size: 0.76rem;" id="lit-updated"></span>
                </div>
            </div>
            <div class="hw-grid">
                <div class="hw-metric">
                    <div class="hw-metric-label">검색됨 (관련 문헌 1건↑)</div>
                    <div class="hw-metric-value" id="lit-covered" style="color: var(--accent-green);">-</div>
                    <div class="hw-metric-sub" id="lit-covered-sub" style="font-size:0.62rem;color:var(--text-sub);line-height:1;"></div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">근거 사용 가능</div>
                    <div class="hw-metric-value" id="lit-evidence" style="color: var(--accent-blue);">-</div>
                    <div class="hw-metric-sub" style="font-size:0.62rem;color:var(--text-sub);line-height:1;">초록·DOI·영향 문헌 충족</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">보고서 사용 가능</div>
                    <div class="hw-metric-value" id="lit-report" style="color: var(--accent-green);">-</div>
                    <div class="hw-metric-sub" style="font-size:0.62rem;color:var(--text-sub);line-height:1;">섹션 2개↑ 인용검증 통과</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">국내 근거 부족 종</div>
                    <div class="hw-metric-value" id="lit-domestic-gap" style="color: var(--accent-amber);">-</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">제목만 확보 (초록 없음)</div>
                    <div class="hw-metric-value" id="lit-title-only">-</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">수집 문헌 총계</div>
                    <div class="hw-metric-value" id="lit-papers" style="color: var(--accent-blue);">-</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">출처 국내·볼트·해외·CR·S2</div>
                    <div class="hw-metric-value" id="lit-sources" style="font-size:1.15rem;color: var(--accent-amber);">-</div>
                </div>
                <div class="hw-metric">
                    <div class="hw-metric-label">관련 문헌 미확보 종</div>
                    <div class="hw-metric-value" id="lit-remaining">-</div>
                    <div class="hw-metric-sub" id="lit-zero-sub" style="font-size:0.62rem;color:var(--text-sub);line-height:1;"></div>
                </div>
            </div>
            <div class="service-row">
                <span id="lit-category">분류군: -</span>
            </div>
            <div style="overflow-x:auto;">
                <table style="width:100%;font-size:0.72rem;">
                    <thead><tr><th>검색 출처</th><th>성공</th><th>0건</th><th>429</th><th>오류</th><th>최근 성공</th><th>다음 재시도 · 상태</th></tr></thead>
                    <tbody id="lit-source-state"><tr><td colspan="7">-</td></tr></tbody>
                </table>
            </div>
        </div>
    </div>

    <div class="ai-activity">
        <div class="ai-card" id="atom-ai-card">
            <div class="ai-card-header">
                <span>ATOM AI 작업 현황</span>
                <span class="ai-state" id="atom-ai-state">대기</span>
            </div>
            <div class="ai-task" id="atom-ai-task">신규 파일 감시 중</div>
            <div class="ai-meta">
                <div id="atom-ai-job">작업: -</div>
                <div id="atom-ai-queue">큐: -</div>
                <div id="atom-ai-next">다음: -</div>
                <div id="atom-ai-role">역할: 1차 요약·분류·배정</div>
            </div>
        </div>
        <div class="ai-card" id="mac-ai-card">
            <div class="ai-card-header">
                <span>AURUM MAC AI 작업 현황</span>
                <span class="ai-state" id="mac-ai-state">대기</span>
            </div>
            <div class="ai-task" id="mac-ai-task">작업 슬롯 대기</div>
            <div class="ai-meta">
                <div id="mac-ai-job">작업: -</div>
                <div id="mac-ai-queue">큐: -</div>
                <div id="mac-ai-next">다음: -</div>
                <div id="mac-ai-role">역할: 초안·RAG·검토</div>
            </div>
        </div>
    </div>

    <!-- 하드웨어 자원 및 이력 분할 레이아웃 -->
    <div class="content-layout">
        <!-- 좌측: 하드웨어 리소스 -->
        <div class="hw-section">
            <h2 class="panel-title">⚙️ 실시간 하드웨어 리소스</h2>

            <!-- ATOM SERVER -->
            <div class="hw-card">
                <div class="hw-card-header">
                    <span>🤖 ATOM SERVER (아톰 서버 - 8 Workers)</span>
                    <span style="color: var(--accent-blue)">Online</span>
                </div>
                <div class="hw-grid">
                    <div class="hw-metric">
                        <div class="hw-metric-label">CPU 사용량</div>
                        <div class="hw-metric-value" id="atom-cpu">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">RAM 사용량</div>
                        <div class="hw-metric-value" id="atom-ram">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">CPU 최고온도</div>
                        <div class="hw-metric-value" id="atom-temp">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">GPU 표시값</div>
                        <div class="hw-metric-value" id="atom-gpu-util">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">GPU 온도</div>
                        <div class="hw-metric-value" id="atom-gpu-temp">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">VRAM 점유율</div>
                        <div class="hw-metric-value" id="atom-gpu-vram">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">GPU 소비전력</div>
                        <div class="hw-metric-value" id="atom-gpu-power">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">실제 생성속도</div>
                        <div class="hw-metric-value" id="atom-token-rate">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">추론 실행·대기</div>
                        <div class="hw-metric-value" id="atom-request-state">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">배치·증분색인</div>
                        <div class="hw-metric-value" id="atom-batch-state" style="font-size:1.05rem;">-</div>
                    </div>
                </div>
            </div>

            <!-- AURUM MACBOOK -->
            <div class="hw-card">
                <div class="hw-card-header">
                    <span>💻 AURUM MACBOOK (아우룸 맥북)</span>
                    <span style="color: var(--accent-green)" id="mac-title-status">Online</span>
                </div>
                <div class="hw-grid">
                    <div class="hw-metric">
                        <div class="hw-metric-label">맥북 CPU 사용량</div>
                        <div class="hw-metric-value" id="mac-cpu">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">맥북 RAM 사용량</div>
                        <div class="hw-metric-value" id="mac-ram">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">맥북 CPU 온도</div>
                        <div class="hw-metric-value" id="mac-temp">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">맥북 GPU 사용량</div>
                        <div class="hw-metric-value" id="mac-gpu">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">가공 상태</div>
                        <div class="hw-metric-value" style="font-size: 0.9rem;" id="mac-status">-</div>
                    </div>
                    <div class="hw-metric">
                        <div class="hw-metric-label">Ollama 상태</div>
                        <div class="hw-metric-value" style="font-size: 0.8rem; overflow: hidden; text-overflow: ellipsis;" id="mac-ollama">-</div>
                    </div>
                </div>
            </div>
        </div>

        <!-- 가운데: 아우룸 맥북 가공 파일 이력 -->
        <div class="history-section">
            <h2 class="panel-title">💻 AURUM MACBOOK 가공 이력</h2>
            <div class="table-container">
                <table>
                    <thead>
                        <tr>
                            <th>파일명</th>
                            <th>분류군</th>
                            <th>상태</th>
                            <th>시각</th>
                        </tr>
                    </thead>
                    <tbody id="mac-history-table-body">
                        <!-- Javascript 가 실시간 삽입 -->
                    </tbody>
                </table>
            </div>
        </div>

        <!-- 우측: 아톰 서버 가공 파일 이력 -->
        <div class="history-section">
            <h2 class="panel-title">🤖 ATOM SERVER 가공 이력</h2>
            <div class="table-container">
                <table>
                    <thead>
                        <tr>
                            <th>파일명</th>
                            <th>분류군</th>
                            <th>상태</th>
                            <th>시각</th>
                        </tr>
                    </thead>
                    <tbody id="atom-history-table-body">
                        <!-- Javascript 가 실시간 삽입 -->
                    </tbody>
                </table>
            </div>
        </div>
    </div>


    <div class="modal-backdrop" id="pipeline-modal" aria-hidden="true">
        <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="pipeline-modal-title">
            <div class="modal-header">
                <div class="modal-title" id="pipeline-modal-title">파이프라인 상세</div>
                <button class="modal-close" id="pipeline-modal-close" type="button">닫기</button>
            </div>
            <div class="modal-body" id="pipeline-modal-body">불러오는 중...</div>
        </div>
    </div>

    <script>
        const numberFromText = (value) => {
            if (value === null || value === undefined) return NaN;
            const matched = String(value).match(/[0-9]+(?:[.][0-9]+)?/);
            return matched ? Number(matched[0]) : NaN;
        };

        const clearState = (el) => {
            if (!el) return;
            el.classList.remove('is-normal', 'is-warn', 'is-critical', 'is-offline');
        };

        const applyState = (el, state) => {
            if (!el) return;
            clearState(el);
            if (state) el.classList.add(state);
        };

        const stateForMetric = (value, kind) => {
            const text = String(value || '');
            const low = text.toLowerCase();
            if (low.includes('offline') || low.includes('n/a') || low.includes('unknown')) return 'is-offline';
            const num = numberFromText(text);
            if (!Number.isFinite(num)) return '';
            if (kind === 'temp') return num >= 82 ? 'is-critical' : (num >= 70 ? 'is-warn' : 'is-normal');
            if (kind === 'load') return num >= 92 ? 'is-critical' : (num >= 80 ? 'is-warn' : 'is-normal');
            if (kind === 'count-risk') return num > 0 ? 'is-warn' : 'is-normal';
            return '';
        };

        const updateMetric = (id, value, kind) => {
            const el = document.getElementById(id);
            if (!el) return;
            el.textContent = value;
            applyState(el.closest('.hw-metric, .metric-card'), stateForMetric(value, kind));
        };

        const updateSyncMeta = (text, isError) => {
            const el = document.getElementById('last-sync');
            if (!el) return;
            el.textContent = text;
            el.classList.toggle('is-error', Boolean(isError));
        };

        const stageLabels = {
            published: '배포 완료',
            admin: '승인대기',
            inflight: '처리중',
            corpus: '클린 코퍼스',
            review: '승인대기',
            drafting: '초안 작성',
            raw: '원문 분석'
        };

        const escapeHtml = (value) => String(value ?? '')
            .replaceAll('&', '&amp;')
            .replaceAll('<', '&lt;')
            .replaceAll('>', '&gt;')
            .replaceAll('"', '&quot;')
            .replaceAll("'", '&#39;');

        const modal = document.getElementById('pipeline-modal');
        const modalTitle = document.getElementById('pipeline-modal-title');
        const modalBody = document.getElementById('pipeline-modal-body');
        const closePipelineModal = () => {
            modal.classList.remove('is-open');
            modal.setAttribute('aria-hidden', 'true');
        };

        const openPipelineModal = async (kind) => {
            modal.classList.add('is-open');
            modal.setAttribute('aria-hidden', 'false');
            modalTitle.textContent = `${stageLabels[kind] || kind} 상세`;
            modalBody.innerHTML = '<div class="modal-note">목록을 불러오는 중입니다...</div>';
            try {
                const response = await fetch(`/api/pipeline?kind=${encodeURIComponent(kind)}`);
                const data = await response.json();
                if (!response.ok || data.ok === false) throw new Error(data.error || '목록 조회 실패');
                const localCount = data.local_count || 0;
                const macPending = Number(data.mac_admin_pending);
                const syncNote = kind === 'admin' && macPending > localCount
                    ? `<div class="modal-note">맥 승인대기 ${macPending.toLocaleString()}건 중 아톰에 동기화된 항목은 ${localCount.toLocaleString()}건입니다. <button class="action-btn" data-action="sync_mac_pending" type="button">맥 승인대기 회수</button></div>`
                    : '';
                const balanceNote = kind === 'inflight'
                    ? '<div class="modal-note">아톰 RAM 사용률 대신 MemAvailable·PSI·swap·맥 큐를 기준으로 점검합니다. <button class="action-btn" data-action="balance_mac_work" type="button">맥 배정 점검</button></div>'
                    : '';
                const rows = (data.items || []).map(renderPipelineItem).join('');
                modalBody.innerHTML = syncNote + balanceNote + (rows || '<div class="modal-note">표시할 로컬 항목이 없습니다.</div>');
            } catch (error) {
                modalBody.innerHTML = `<div class="modal-note">${escapeHtml(error.message)}</div>`;
            }
        };

        const renderPipelineItem = (item) => {
            const actions = item.actionable ? `
                <div class="pipeline-buttons">
                    <button class="action-btn approve" data-action="approve" data-job-id="${escapeHtml(item.job_id)}" type="button">승인</button>
                    <button class="action-btn reject" data-action="reject" data-job-id="${escapeHtml(item.job_id)}" type="button">거절</button>
                </div>` : '<div></div>';
            return `
                <div class="pipeline-item">
                    <div>
                        <div class="pipeline-item-title">${escapeHtml(item.title || item.job_id)}</div>
                        <div class="pipeline-item-meta">${escapeHtml(stageLabels[item.stage] || item.stage)} · ${escapeHtml(item.status || '상태 없음')} · ${escapeHtml(item.updated || '')} · ${escapeHtml(item.job_id)}</div>
                        <div class="pipeline-preview">${escapeHtml(item.preview || '미리보기 없음')}</div>
                    </div>
                    ${actions}
                </div>`;
        };

        const runMacPendingSync = async () => {
            if (!confirm('맥 승인대기 항목을 아톰 승인대기함으로 회수하시겠습니까?')) return;
            modalBody.innerHTML = '<div class="modal-note">맥 승인대기 항목을 회수하는 중입니다...</div>';
            const response = await fetch('/api/pipeline/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'sync_mac_pending' })
            });
            const data = await response.json();
            if (!response.ok || data.ok === false) {
                alert(data.error || '맥 승인대기 회수 실패');
                await openPipelineModal('admin');
                return;
            }
            alert(data.message || '맥 승인대기 회수 완료');
            await openPipelineModal('admin');
            await fetchMetrics();
        };

        const runMacWorkBalance = async () => {
            const response = await fetch('/api/pipeline/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'balance_mac_work' })
            });
            const data = await response.json();
            if (!response.ok || data.ok === false) {
                alert(data.error || '맥 배정 점검 실패');
                return;
            }
            const selected = (data.selected_jobs || []).join(', ') || '없음';
            alert(`${data.message || '맥 배정 점검 완료'}\n선택 후보: ${selected}\n실제 복사는 수행하지 않았습니다.`);
        };

        const runPipelineAction = async (jobId, action) => {
            const label = action === 'approve' ? '승인' : '거절';
            if (!confirm(`${jobId} 항목을 ${label}하시겠습니까?`)) return;
            const response = await fetch('/api/pipeline/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ job_id: jobId, action })
            });
            const data = await response.json();
            if (!response.ok || data.ok === false) {
                alert(data.error || `${label} 실패`);
                return;
            }
            alert(data.message || `${label} 완료`);
            await openPipelineModal('admin');
            await fetchMetrics();
        };

        document.querySelectorAll('[data-pipeline-kind]').forEach((el) => {
            el.addEventListener('click', () => openPipelineModal(el.dataset.pipelineKind));
        });
        document.getElementById('pipeline-modal-close').addEventListener('click', closePipelineModal);
        modal.addEventListener('click', (event) => {
            if (event.target === modal) closePipelineModal();
        });
        modalBody.addEventListener('click', (event) => {
            const syncButton = event.target.closest('[data-action="sync_mac_pending"]');
            if (syncButton) {
                runMacPendingSync();
                return;
            }
            const balanceButton = event.target.closest('[data-action="balance_mac_work"]');
            if (balanceButton) {
                runMacWorkBalance();
                return;
            }
            const button = event.target.closest('[data-action][data-job-id]');
            if (!button) return;
            runPipelineAction(button.dataset.jobId, button.dataset.action);
        });

        const activityLabels = { active: '작업중', waiting: '대기중', idle: '감시중' };
        const updateActivity = (prefix, activity) => {
            const card = document.getElementById(`${prefix}-ai-card`);
            if (!card || !activity) return;
            card.classList.remove('is-active', 'is-waiting');
            if (activity.state === 'active') card.classList.add('is-active');
            if (activity.state === 'waiting') card.classList.add('is-waiting');
            document.getElementById(`${prefix}-ai-state`).textContent = activityLabels[activity.state] || activity.state || '대기';
            document.getElementById(`${prefix}-ai-task`).textContent = activity.headline || '-';
            document.getElementById(`${prefix}-ai-job`).textContent = `작업: ${activity.job || '-'}`;
            document.getElementById(`${prefix}-ai-queue`).textContent = `큐: ${activity.queue || '-'}`;
            document.getElementById(`${prefix}-ai-next`).textContent = `다음: ${activity.next || '-'}`;
        };

        async function fetchMetrics() {
            try {
                const response = await fetch('/api/metrics');
                if (!response.ok) throw new Error('API Response Error');
                const data = await response.json();

                // 1. 최상단 지표 갱신
                updateMetric('val-processed', data.catalogued.toLocaleString(), '');
                updateMetric('val-success', data.summary_done.toLocaleString(), '');
                updateMetric('val-failed', data.summary_failed.toLocaleString(), 'count-risk');
                updateMetric('val-remaining', data.summary_pending.toLocaleString(), '');

                // 2. 진행률 바 갱신 (실제 잔여 작업 = AI 요약 기준, 100% clamp)
                document.getElementById('progress-text').innerText = data.summary_progress + '%';
                document.getElementById('progress-bar').style.width = data.summary_progress + '%';
                document.getElementById('catalog-info').innerText =
                    `· 카탈로그 ${data.catalogued.toLocaleString()}건 (${data.catalog_progress}%)`
                    + (data.summary_excluded ? ` · 요약 제외 ${data.summary_excluded.toLocaleString()}` : '')
                    + (data.extract_failed ? ` · 추출실패 ${data.extract_failed.toLocaleString()}` : '');

                // 3. 아톰 리소스 갱신
                updateMetric('atom-cpu', data.atom.cpu, 'load');
                updateMetric('atom-ram', data.atom.ram, 'load');
                updateMetric('atom-temp', data.atom.temp, 'temp');
                updateMetric('atom-gpu-util', data.atom.gpu_util, 'load');
                updateMetric('atom-gpu-temp', data.atom.gpu_temp, 'temp');
                updateMetric('atom-gpu-vram', data.atom.gpu_vram, '');
                updateMetric('atom-gpu-power', data.atom.gpu_power || 'N/A', '');
                if (data.efficiency) {
                    const ef = data.efficiency;
                    updateMetric('atom-token-rate', `${Number(ef.generated_tokens_per_sec || 0).toFixed(1)} tok/s`, '');
                    updateMetric('atom-request-state', `${ef.running_requests || 0} · ${ef.waiting_requests || 0}`, (ef.waiting_requests || 0) > 0 ? 'count-risk' : '');
                    const batchState = (ef.batch_worker || {}).state || 'unknown';
                    const indexState = (ef.incremental_index || {}).state || 'unknown';
                    const queueState = ((ef.event_queue || {}).status || {});
                    const queueText = `대기 ${queueState.pending || 0} · 격리 ${queueState.quarantined_missing || 0} · 실패 ${queueState.failed || 0}`;
                    updateMetric('atom-batch-state', `${batchState} · ${indexState} | ${queueText}`, '');
                }

                // 4. 맥북 리소스 갱신
                updateMetric('mac-cpu', data.mac.cpu, 'load');
                updateMetric('mac-ram', data.mac.ram, 'load');
                updateMetric('mac-temp', data.mac.temp, 'temp');
                updateMetric('mac-gpu', data.mac.gpu, 'load');
                updateMetric('mac-status', data.mac.status, '');
                updateMetric('mac-ollama', data.mac.ollama, '');

                const macTitle = `💻 AURUM MACBOOK (아우룸 맥북 - ${data.mac.workers} Workers)`;
                document.getElementById('mac-title-status').previousElementSibling.innerText = macTitle;
                document.getElementById('mac-title-status').innerText = data.mac.cpu === 'Offline' ? 'Offline' : 'Online';
                document.getElementById('mac-title-status').style.color = data.mac.cpu === 'Offline' ? 'var(--accent-red)' : 'var(--accent-green)';

                // 4.5 005 협업 파이프라인 현황
                if (data.pipeline) {
                    const pp = data.pipeline;
                    updateMetric('pipe-published', (pp.published || 0).toLocaleString(), '');
                    // 승인대기 = 아톰 review_pending + 맥 admin_pending 합산(사람 승인 총 대기).
                    const atomAdmin = (pp.admin_pending >= 0 ? pp.admin_pending : 0);
                    const macAdmin = (pp.mac_admin_pending >= 0 ? pp.mac_admin_pending : 0);
                    const totalAdmin = (typeof pp.total_admin_pending === 'number' && pp.total_admin_pending >= 0)
                        ? pp.total_admin_pending : (atomAdmin + macAdmin);
                    updateMetric('pipe-admin', totalAdmin, totalAdmin > 0 ? 'count-risk' : '');
                    const adminSub = document.getElementById('pipe-admin-sub');
                    if (adminSub) adminSub.innerText = totalAdmin > 0 ? (`아톰 ${atomAdmin} · 맥 ${macAdmin}` + (pp.mac_hold_summary ? ` │ 보류 ${pp.mac_hold_summary}` : '')) : '';
                    updateMetric('pipe-inflight', ((pp.raw||0)+(pp.drafting_atom||0)+(pp.review_pending||0)), '');
                    updateMetric('pipe-corpus', (pp.corpus_docs || 0).toLocaleString(), '');
                    document.getElementById('pipe-updated').innerText = (pp.overnight_updated ? ('· 코퍼스 갱신 ' + pp.overnight_updated) : '') + (pp.mac_gate_summary ? ('  🛡 ' + pp.mac_gate_summary) : '');
                    const dot = (s) => s === 'active' ? '🟢' : (s === 'stopped' ? '🔴' : '⚪');
                    document.getElementById('pipe-svc-atom').innerText =
                        `엔진${dot(pp.svc_engine)} 추적기${dot(pp.svc_tracker)} 배포기${dot(pp.svc_deployer)}`;
                    document.getElementById('pipe-svc-mac').innerText =
                        `launchd ${pp.mac_launchd === 'active' ? '🟢' : (pp.mac_launchd === 'inactive' ? '🔴' : '⚪')}`
                        + (pp.mac_drafting > 0 ? ` · 초안작성중 ${pp.mac_drafting}` : '')
                        + (pp.mac_updated ? ` (${pp.mac_updated})` : '');
                }

                // 4.6 법정보호종 문헌 커버리지 (2차 지식축적)
                if (data.literature) {
                    const lt = data.literature;
                    const bs = lt.by_source || {};
                    const total = lt.total_species || 282;
                    const stage = (v) => (v === undefined || v === null) ? '-' : `${v} / ${total}`;
                    updateMetric('lit-covered', stage(lt.discovered), '');
                    updateMetric('lit-evidence', stage(lt.evidence_ready), '');
                    updateMetric('lit-report', stage(lt.report_ready), '');
                    updateMetric('lit-domestic-gap', lt.domestic_gap ?? '-', '');
                    updateMetric('lit-title-only', lt.title_only ?? '-', '');
                    const cSub = document.getElementById('lit-covered-sub');
                    if (cSub) cSub.innerText = `원장상 문헌 보유 ${lt.covered||0}종 (무관 문헌 포함)`;
                    const srcBody = document.getElementById('lit-source-state');
                    const srcRows = Object.entries(lt.sources || {});
                    if (srcBody && srcRows.length) {
                        srcBody.replaceChildren(...srcRows.map(([name, r]) => {
                            const tr = document.createElement('tr');
                            [name, r.success_count, r.zero_count, r['429_count'], r.error_count,
                             r.last_success || '-', r.retry_at || (r.error && !r.success_count ? r.error : '-')]
                                .forEach(v => { const td = document.createElement('td'); td.textContent = v; tr.appendChild(td); });
                            return tr;
                        }));
                    }
                    updateMetric('lit-papers', (lt.papers_total||0).toLocaleString(), '');
                    const domesticSources = (bs.KCI||0) + (bs.web||0) + (bs.news||0) + (bs['지식백과']||0);
                    updateMetric('lit-sources', `${domesticSources}·${bs.vault||0}·${bs.foreign||0}·${bs.crossref||0}·${bs.semantic_scholar||0}`, '');
                    const zSub = document.getElementById('lit-zero-sub');
                    if (zSub) zSub.innerText = `미탐색 ${lt.remaining||0} · 검색0건 ${lt.zero_hit||0}`;
                    updateMetric('lit-remaining', (lt.total_species||282) - (lt.discovered||0), '');
                    const luEl = document.getElementById('lit-updated');
                    if (luEl) luEl.innerText = lt.updated ? ('· 갱신 ' + lt.updated) : '';
                    const cat = lt.by_category || {};
                    const parts = Object.keys(cat).filter(k => (cat[k].covered||0) > 0)
                        .map(k => `${k} ${cat[k].covered}/${cat[k].total}`);
                    const catEl = document.getElementById('lit-category');
                    if (catEl) catEl.innerText = '분류군: ' + (parts.length ? parts.join(' · ') : '수집 전');
                }

                if (data.ai_activity) {
                    updateActivity('atom', data.ai_activity.atom);
                    updateActivity('mac', data.ai_activity.mac);
                }

                // 5. 가공 이력 테이블 갱신 (부드럽게 각각 덮어쓰기)
                const buildTableRows = (files) => {
                    let html = '';
                    if (files && files.length > 0) {
                        files.forEach(file => {
                            const badgeClass = (file.status === '요약완료' || file.status.includes('완료')) ? 'badge-success'
                                : (file.status === '요약대기' || file.status.includes('대기') || file.status.includes('가공중')) ? 'badge-pending' : 'badge-fail';
                            html += `
                                <tr>
                                    <td>${file.filename}</td>
                                    <td>${file.category}</td>
                                    <td><span class="badge ${badgeClass}">${file.status}</span></td>
                                    <td>${file.time}</td>
                                </tr>
                            `;
                        });
                    } else {
                        html = '<tr><td colspan="4" style="text-align: center; color: var(--text-sub);">실시간 대기 중...</td></tr>';
                    }
                    return html;
                };

                document.getElementById('mac-history-table-body').innerHTML = buildTableRows(data.recent_files_mac);
                document.getElementById('atom-history-table-body').innerHTML = buildTableRows(data.recent_files_atom);
                updateSyncMeta('마지막 동기화 ' + new Date().toLocaleTimeString('ko-KR', { hour12: false }), false);

            } catch (error) {
                updateSyncMeta('동기화 실패', true);
                console.error("Failed to sync metrics:", error);
            }
        }

        // 초기 로드 후 5초마다 깜빡임 없이 데이터만 리액티브 갱신
        fetchMetrics();
        setInterval(fetchMetrics, 5000);

        // 운영 관제형 화면에서는 장식 애니메이션을 비활성화한다.
        const canvas = document.getElementById('particle-canvas');
        if (canvas) canvas.width = canvas.height = 0;
    </script>
</body>
</html>
"""

def run(server_class=HTTPServer, handler_class=LiveMonitorHandler, port=8502):
    # 백그라운드 캐시 수집 데몬 활성화
    t = threading.Thread(target=cache_updater_loop, daemon=True)
    t.start()

    server_address = ('', port)
    httpd = server_class(server_address, handler_class)
    print(f"[Live Server Started] Serving Live Dashboard on port {port}...", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("[Live Server Stopped]")

if __name__ == '__main__':
    run()
