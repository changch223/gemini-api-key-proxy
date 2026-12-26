from flask import Flask, make_response, redirect, render_template, request, jsonify
from collections import deque
import hmac
import json
import os
import threading
import time
import requests

import jury
import jury_text
import trial

app = Flask(__name__)
# 画像3枚（各1MB未満）＋テキストで十分な上限。巨大なリクエストは受け付けない
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# 受け付けるトークン。SECRET_TOKENS（カンマ区切り）で複数指定でき、
# 旧 SECRET_TOKEN も併用できる（トークン切り替えの移行期間用）。
ACCEPTED_TOKENS = [
    t.strip()
    for t in (os.getenv("SECRET_TOKENS", "") + "," + os.getenv("SECRET_TOKEN", "")).split(",")
    if t.strip()
]


def _env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


# 回数制限（インスタンスごとのメモリ上で数える簡易なもの。0 で無効）
RATE_LIMIT_WINDOW_SECONDS = 600
RATE_LIMIT_PER_10MIN = _env_int("RATE_LIMIT_PER_10MIN", 20)   # 1つのIPから10分あたり
RATE_LIMIT_PER_DAY = _env_int("RATE_LIMIT_PER_DAY", 100)      # 1つのIPから24時間あたり
GLOBAL_DAILY_LIMIT = _env_int("GLOBAL_DAILY_LIMIT", 5000)     # 全体で24時間あたり（課金の上限ガード）
DAY_SECONDS = 24 * 60 * 60

_hits_by_ip = {}
_hits_global = deque()
_rate_lock = threading.Lock()

# 通知用のログ。Cloud Logging のログベースのアラートが "PROXY_ALERT" を含む行を拾い、
# メールで知らせる（設定は Google Cloud 側。宛先はここには書かない）。
# 攻撃中にログが溢れないよう、同じ種類は ALERT_LOG_INTERVAL 秒に1行だけ出す。
ALERT_LOG_INTERVAL = 60
_last_alert = {}
_alert_lock = threading.Lock()


def log_alert(kind, detail):
    now = time.time()
    with _alert_lock:
        if now - _last_alert.get(kind, 0) < ALERT_LOG_INTERVAL:
            return
        _last_alert[kind] = now
    print(f"PROXY_ALERT service=myakuari kind={kind} {detail}", flush=True)


def is_authorized():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return False
    token = auth_header[len("Bearer "):].encode()
    return any(hmac.compare_digest(token, accepted.encode()) for accepted in ACCEPTED_TOKENS)


def client_ip():
    """
    Cloud Run では X-Forwarded-For の末尾が実際の接続元。
    先頭側はクライアントが自由に書けるので使わない。
    """
    forwarded = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    return forwarded[-1] if forwarded else (request.remote_addr or "unknown")


def check_rate_limit(ip):
    """制限内なら None、超えていたら再試行までの秒数を返す。"""
    retry_after, alert = _check_rate_limit(ip)
    if alert:
        log_alert(*alert)
    return retry_after


def _check_rate_limit(ip):
    """(再試行までの秒数 or None, 通知 (kind, detail) or None) を返す。"""
    now = time.time()
    with _rate_lock:
        while _hits_global and now - _hits_global[0] > DAY_SECONDS:
            _hits_global.popleft()
        hits = _hits_by_ip.setdefault(ip, deque())
        while hits and now - hits[0] > DAY_SECONDS:
            hits.popleft()

        if GLOBAL_DAILY_LIMIT and len(_hits_global) >= GLOBAL_DAILY_LIMIT:
            return (int(DAY_SECONDS - (now - _hits_global[0])) + 1,
                    ("global_day_limit", f"limit={GLOBAL_DAILY_LIMIT} ip={ip}"))
        if RATE_LIMIT_PER_DAY and len(hits) >= RATE_LIMIT_PER_DAY:
            return (int(DAY_SECONDS - (now - hits[0])) + 1,
                    ("ip_day_limit", f"limit={RATE_LIMIT_PER_DAY} ip={ip}"))
        if RATE_LIMIT_PER_10MIN:
            recent = [t for t in hits if now - t <= RATE_LIMIT_WINDOW_SECONDS]
            if len(recent) >= RATE_LIMIT_PER_10MIN:
                return (int(RATE_LIMIT_WINDOW_SECONDS - (now - recent[0])) + 1,
                        ("ip_10min_limit", f"limit={RATE_LIMIT_PER_10MIN} ip={ip}"))

        hits.append(now)
        _hits_global.append(now)
        # 使われなくなったIPの記録を掃除する
        if len(_hits_by_ip) > 20000:
            for key in [k for k, v in _hits_by_ip.items() if not v or now - v[-1] > DAY_SECONDS]:
                del _hits_by_ip[key]
        # 全体の上限の 80% に達したら、止まる前に知らせる
        if GLOBAL_DAILY_LIMIT and len(_hits_global) == (GLOBAL_DAILY_LIMIT * 4 + 4) // 5:
            return None, ("global_day_80pct", f"count={len(_hits_global)} limit={GLOBAL_DAILY_LIMIT}")
        return None, None

# モデルはサーバー側で決める（先頭から順に試し、提供終了(404)なら次へフォールバック）。
# 配布済みアプリが古い model_name を送ってきても壊れないよう、クライアント指定は使わない。
GEMINI_MODELS = [
    m.strip()
    for m in os.getenv("GEMINI_MODELS", "gemini-2.5-flash,gemini-3.8-flash").split(",")
    if m.strip()
]

def normalize_system_instruction(si):
    """
    iOS 側が string を送ってくる可能性もあるので、
    REST の systemInstruction(Content形式) に合わせる最小ガード。
    既に dict(Content) ならそのまま返す。
    """
    if si is None:
        return None
    if isinstance(si, dict):
        return si
    if isinstance(si, str) and si.strip():
        return {"parts": [{"text": si}]}
    return None

@app.route("/whoami", methods=["GET"])
def whoami():
    """設定確認用。認証済みの呼び出し元に、回数制限で使うIPと現在の制限値を返す。"""
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({
        "ip": client_ip(),
        "limits": {
            "per_10min": RATE_LIMIT_PER_10MIN,
            "per_day": RATE_LIMIT_PER_DAY,
            "global_per_day": GLOBAL_DAILY_LIMIT,
        },
        "accepted_tokens": len(ACCEPTED_TOKENS),
    })


@app.route("/", methods=["POST"])
def proxy_to_gemini():
    # 1) Auth
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    # 1.5) 回数制限（認証を通ったリクエストだけ数える）
    retry_after = check_rate_limit(client_ip())
    if retry_after is not None:
        response = jsonify({"error": "Too Many Requests"})
        response.headers["Retry-After"] = str(retry_after)
        return response, 429

    # 2) Body
    try:
        data = request.get_json()
        if data is None:
            raise ValueError("Missing JSON payload")
    except Exception as e:
        return jsonify({"error": f"Bad Request: {str(e)}"}), 400

    # 3) クライアントの model_name は無視する（提供終了モデルを固定で送る旧バージョン対策）
    data.pop("model_name", None)

    payload = {}

    # 4) contents を今まで通りマージ（ただし role を付ける：2.5で安定）
    if "contents" in data:
        merged_parts = []
        for content in data["contents"]:
            if isinstance(content, dict) and "parts" in content:
                merged_parts.extend(content["parts"])
        if merged_parts:
            payload["contents"] = [{
                "role": "user",          # CHANGE（2.5で安定）
                "parts": merged_parts
            }]

    # 5) その他は今まで通りコピー
    if "generationConfig" in data:
        payload["generationConfig"] = data["generationConfig"]

    # system_instruction は REST では systemInstruction（camelCase）
    if "system_instruction" in data:
        si = normalize_system_instruction(data["system_instruction"])
        if si:
            payload["systemInstruction"] = si  # CHANGE

    if "tools" in data:
        payload["tools"] = data["tools"]
    if "safetySettings" in data:
        payload["safetySettings"] = data["safetySettings"]

    # 6) Structured Output を generationConfig に付与（REST は camelCase）
    if "generationConfig" not in payload:
        payload["generationConfig"] = {}

    # CHANGE: snake_case → camelCase
    payload["generationConfig"]["responseMimeType"] = "application/json"
    payload["generationConfig"]["responseSchema"] = {
        "type": "object",
        "properties": {
            "couple_possibility": {"type": "integer"},
            "judgment_reason": {"type": "string"},
            "improvement_suggestion": {"type": "string"},
            "encouragement_message": {"type": "string"}
        },
        "required": [
            "couple_possibility",
            "judgment_reason",
            "improvement_suggestion",
            "encouragement_message"
        ],
        # 数字は、理由を書き終えたあとに決めさせる
        "propertyOrdering": [
            "judgment_reason",
            "couple_possibility",
            "improvement_suggestion",
            "encouragement_message"
        ]
    }

    # CHANGE: 2.5で「思考」混入を避けたいので最小でOFF
    payload["generationConfig"]["thinkingConfig"] = {
        "includeThoughts": False,
        "thinkingBudget": 0
    }

    headers = {"Content-Type": "application/json"}

    response = None
    for model_name in GEMINI_MODELS:
        gemini_api_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        try:
            response = requests.post(gemini_api_url, headers=headers, json=payload, timeout=60)
        except requests.RequestException as e:
            log_alert("gemini_error", f"status={type(e).__name__}")
            return jsonify({"error": f"Failed to call Gemini API: {type(e).__name__}"}), 502
        # 404 = モデル提供終了。次の候補で再試行する
        if response.status_code != 404:
            break
        app.logger.warning("Gemini model unavailable: %s", model_name)
        log_alert("model_unavailable", f"model={model_name}")

    if response is None:
        return jsonify({"error": "No Gemini model configured"}), 500

    if response.status_code != 200:
        log_alert("gemini_error", f"status={response.status_code}")
        try:
            return jsonify({
                "error": f"Gemini API error: {response.status_code}",
                "detail": response.json()
            }), response.status_code
        except Exception:
            return jsonify({
                "error": f"Gemini API error: {response.status_code}",
                "detail": response.text
            }), response.status_code

    try:
        result = response.json()
    except Exception:
        return jsonify({"error": "Failed to parse Gemini API response"}), 500

    return jsonify(result)


# ---------------------------------------------------------------------------
# v3: 恋の法廷（/v1/trial）と友だちの陪審（/v1/jury, /j/<id>）
# ---------------------------------------------------------------------------

TRIAL_MODELS = [
    m.strip()
    for m in os.getenv("TRIAL_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",")
    if m.strip()
]
TRIAL_THINKING_LEVEL = os.getenv("TRIAL_THINKING_LEVEL", "low")
# アプリ側のタイムアウト（90秒）より先にこちらが答える
TRIAL_DEADLINE_SECONDS = 80

jury_box = jury.Jury()
_jury_status = {"at": 0.0, "ok": False}
_web_hits = {}
WEB_LIMIT_PER_10MIN = 120


def _call_gemini(model_name, payload, timeout):
    # キーは URL に入れない（例外やログに残さないため）
    return requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY or ""},
        json=payload,
        timeout=timeout,
    )


def _run_trial(messages, payload):
    """使えるモデルを順に試す。(result, jury) か、(None, 理由) を返す。"""
    deadline = time.time() + TRIAL_DEADLINE_SECONDS
    reason = "unavailable"
    for model_name in TRIAL_MODELS:
        use_level = bool(TRIAL_THINKING_LEVEL)
        for _ in range(2):
            remaining = deadline - time.time()
            if remaining < 5:
                return None, reason
            config = dict(payload["generationConfig"])
            if use_level:
                config["thinkingConfig"] = {"thinkingLevel": TRIAL_THINKING_LEVEL}
            try:
                response = _call_gemini(model_name, dict(payload, generationConfig=config), min(remaining, 55))
            except requests.RequestException as e:
                log_alert("gemini_error", f"route=trial model={model_name} status={type(e).__name__}")
                break
            if response.status_code == 400 and use_level:
                # 思考の指定を受け付けないモデルなら、指定なしで1回だけやり直す
                use_level = False
                continue
            if response.status_code != 200:
                log_alert("gemini_error", f"route=trial model={model_name} status={response.status_code}")
                break
            try:
                body = response.json()
                candidate = (body.get("candidates") or [None])[0]
                if candidate is None or candidate.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
                    return None, "blocked"
                text = "".join(
                    p.get("text", "") for p in candidate.get("content", {}).get("parts", []) if not p.get("thought")
                )
                return trial.clean_result(json.loads(text), messages)
            except (ValueError, AttributeError, TypeError, KeyError) as e:
                # 会話の内容はログに出さない
                log_alert("trial_bad_output", f"model={model_name} type={type(e).__name__}")
                continue
    return None, reason


def _limited_response(retry_after):
    response = jsonify({"error": "Too Many Requests"})
    response.headers["Retry-After"] = str(retry_after)
    return response, 429


def _web_limited():
    """投票ページと票数確認の連打よけ。判定の回数とは別に数える。"""
    now, ip = time.time(), client_ip()
    with _rate_lock:
        if len(_web_hits) > 20000:
            _web_hits.clear()
        hits = _web_hits.setdefault(ip, deque())
        while hits and now - hits[0] > RATE_LIMIT_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= WEB_LIMIT_PER_10MIN:
            return True
        hits.append(now)
        return False


@app.route("/v1/trial", methods=["POST"])
def hold_trial():
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        lang, messages, note, previous = trial.parse_request(request.get_json(silent=True))
    except trial.BadInput as e:
        return jsonify({"error": f"Bad Request: {e}"}), 400
    retry_after = check_rate_limit(client_ip())
    if retry_after is not None:
        return _limited_response(retry_after)

    result, extra = _run_trial(messages, trial.build_payload(lang, messages, note, previous))
    if result is None:
        return jsonify({"error": extra}), 422 if extra == "blocked" else 502
    if extra and GEMINI_API_KEY:
        result["jury_token"] = trial.sign_jury(extra, result["score"], lang, GEMINI_API_KEY)
    # 個人を特定しない集計用の1行。会話も点数も出さない
    print(f"EVENT service=myakuari kind=trial_ok outcome={result['outcome']} lang={lang}"
          f" retrial={int(previous is not None)}", flush=True)
    return jsonify(result)


@app.route("/v1/config", methods=["GET"])
def app_config():
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    now = time.time()
    if now - _jury_status["at"] > 300:
        _jury_status["at"] = now  # 確認中に来たリクエストは待たせず、前回の結果を返す
        _jury_status["ok"] = jury_box.available()
    return jsonify({"jury": _jury_status["ok"]})


def _jury_down(error):
    log_alert("jury_store", f"type={error}")
    return jsonify({"error": "jury_unavailable"}), 503


@app.route("/v1/jury", methods=["POST"])
def open_jury():
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    if _web_limited():
        return _limited_response(RATE_LIMIT_WINDOW_SECONDS)
    data = request.get_json(silent=True)
    try:
        body = trial.verify_jury((data if isinstance(data, dict) else {}).get("jury_token"), GEMINI_API_KEY or "")
    except trial.BadInput as e:
        return jsonify({"error": f"Bad Request: {e}"}), 400
    try:
        case_id, owner_key, expires = jury_box.create(body)
    except jury.StoreUnavailable as e:
        return _jury_down(e)
    print("EVENT service=myakuari kind=jury_opened", flush=True)
    return jsonify({
        "id": case_id,
        "url": f"https://{request.host}/j/{case_id}",
        "owner_key": owner_key,
        "expires_at": int(expires.timestamp()),
    })


@app.route("/v1/jury/<case_id>", methods=["GET", "DELETE"])
def jury_case(case_id):
    if not is_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    if _web_limited():
        return _limited_response(RATE_LIMIT_WINDOW_SECONDS)
    try:
        if request.method == "DELETE":
            if not jury_box.delete(case_id, request.headers.get("X-Owner-Key", "")):
                return jsonify({"error": "Forbidden"}), 403
            return "", 204
        doc = jury_box.get(case_id)
    except jury.StoreUnavailable as e:
        return _jury_down(e)
    if doc is None:
        return jsonify({"error": "Not Found"}), 404
    return jsonify({k: doc[k] for k in jury.CHOICES})


STORE_URL = "https://apps.apple.com/app/apple-store/id6744615409?pt=127727878&ct=jury&mt=8"


def _ai_choice(score):
    return "yes" if score >= 70 else "maybe" if score >= 40 else "no"


def _my_vote():
    """この端末の投票。3.1 までの Cookie は中身が "1" で、何に投票したかは分からない。"""
    vote = request.cookies.get("voted")
    return vote if vote in jury.CHOICES or vote == "1" else None


def _page(case_id, doc, voted=None, status=200):
    lang = doc["lang"] if doc else (
        request.accept_languages.best_match(["ja", "en", "zh-Hant", "zh-Hans", "ko", "es", "pt-BR"]) or "ja")
    t = jury_text.TEXT.get(lang, jury_text.TEXT["en"])
    html = render_template(
        "jury.html", lang=lang, t=t, doc=doc, gone=doc is None, voted=voted, case_id=case_id,
        choices=[(k, t[k]) for k in jury.CHOICES], store_url=STORE_URL,
        og_image=f"https://{request.host}/static/og-{lang if lang in jury_text.TEXT else 'en'}.png",
        same=doc is not None and voted == _ai_choice(doc["score"]),
        total=sum(doc[k] for k in jury.CHOICES) if doc else 0,
    )
    response = make_response(html, status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    return response


@app.route("/j/<case_id>", methods=["GET"])
def jury_page(case_id):
    if _web_limited():
        return "Too Many Requests", 429
    try:
        doc = jury_box.get(case_id)
    except jury.StoreUnavailable as e:
        log_alert("jury_store", f"type={e}")
        return "Temporarily unavailable", 503
    if doc is None:
        return _page(case_id, None, status=404)
    return _page(case_id, doc, voted=_my_vote())


@app.route("/j/<case_id>/vote", methods=["POST"])
def jury_vote(case_id):
    if _web_limited():
        return "Too Many Requests", 429
    choice = request.form.get("choice")
    if choice not in jury.CHOICES:
        return "Bad Request", 400
    try:
        doc = jury_box.get(case_id)
        if doc is None:
            return _page(case_id, None, status=404)
        previous = _my_vote()
        if previous is None:
            jury_box.vote(case_id, choice)
            # 合計を数えるための1行。どの事件か、何に投票したかは出さない
            first = int(not any(doc[k] for k in jury.CHOICES))
            print(f"EVENT service=myakuari kind=jury_vote first={first}", flush=True)
    except jury.StoreUnavailable as e:
        log_alert("jury_store", f"type={e}")
        return "Temporarily unavailable", 503
    response = redirect(f"/j/{case_id}", code=303)
    # 二重投票よけ。このページだけに送られ、7日で消える。誰が投票したかは分からない
    response.set_cookie("voted", previous or choice, max_age=7 * 86400, path=f"/j/{case_id}",
                        secure=not app.testing, httponly=True, samesite="Lax")
    return response


@app.route("/j/tap/<stage>", methods=["POST"])
def store_tap(stage):
    """アプリへのボタンが押された数。リンクの ping 属性から届く（App Store へは直接移る）。"""
    if stage in ("before", "voted", "gone") and not _web_limited():
        print(f"EVENT service=myakuari kind=store_tap stage={stage}", flush=True)
    return "", 204


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
