#!/usr/bin/env python3
"""Mail.tm 临时邮箱：申请地址 + 轮询取验证码。

用途：muse.ai 登录要邮箱验证码时，跑这个脚本拿到一个临时邮箱地址，
      填进登录页，脚本会把收到的验证码打印出来。

零依赖（纯标准库）。用法：
    python3 mailtm_otp.py                # 申请新地址并开始轮询
    python3 mailtm_otp.py --addr a@b.c --pass xxx   # 复用已有地址
    python3 mailtm_otp.py --timeout 600  # 轮询时长（秒），默认 900
"""
import argparse, json, re, secrets, string, sys, time, urllib.request, urllib.error

API = "https://api.mail.tm"


def req(path, method="GET", token=None, body=None):
    """发一个请求，返回解析后的 JSON。"""
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(API + path, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    r.add_header("Accept", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        raise SystemExit(f"[!] {method} {path} -> HTTP {e.code}: {detail}")


def new_account():
    """申请一个新地址，返回 (address, password, token)。"""
    d = req("/domains")
    domains = d["hydra:member"] if isinstance(d, dict) else d  # 新版返回数组，旧版 hydra 包装
    domain = next((x["domain"] for x in domains if x.get("isActive", True)), None)
    if not domain:
        raise SystemExit("[!] mail.tm 当前未返回可用域名，请稍后重试")
    alphabet_user = string.ascii_lowercase + string.digits
    alphabet_pwd = string.ascii_letters + string.digits
    user = "".join(secrets.choice(alphabet_user) for _ in range(12))
    addr, pwd = f"{user}@{domain}", "".join(secrets.choice(alphabet_pwd) for _ in range(16))
    req("/accounts", "POST", body={"address": addr, "password": pwd})
    token = req("/token", "POST", body={"address": addr, "password": pwd})["token"]
    return addr, pwd, token


def login(addr, pwd):
    return req("/token", "POST", body={"address": addr, "password": pwd})["token"]


CODE_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")


def extract_otp_code(text: str) -> str | None:
    codes = CODE_RE.findall(text or "")
    if not codes:
        return None
    # Prefer 6-digit (or non-year) codes over bare 4-digit calendar years.
    non_years = [c for c in codes if not (len(c) == 4 and 2020 <= int(c) <= 2039)]
    pool = non_years or codes
    six = [c for c in pool if len(c) == 6]
    return six[0] if six else pool[0]


def poll(token, timeout):
    """轮询新邮件，发现验证码就打印。返回验证码或 None。"""
    seen, deadline = set(), time.time() + timeout
    print(f"[*] 开始轮询收件箱（最多 {timeout}s，Ctrl-C 可停）\n")
    while time.time() < deadline:
        try:
            r = req("/messages?page=1", token=token)
            msgs = r["hydra:member"] if isinstance(r, dict) else r
        except (SystemExit, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            time.sleep(3); continue
        for m in msgs:
            if m["id"] in seen:
                continue
            try:
                full = req(f"/messages/{m['id']}", token=token)
            except (SystemExit, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                time.sleep(2); continue
            seen.add(m["id"])
            frm = (full.get("from") or {}).get("address", "?")
            subj = full.get("subject", "")
            body = full.get("text") or full.get("intro") or ""
            print(f"[+] 新邮件  来自 {frm}\n    主题：{subj}")
            code = extract_otp_code(f"{subj}\n{body}")
            print(f"    正文：{body.strip()[:500]}")
            if code:
                print(f"\n>>> 验证码：{code}\n")
                return code
            print("    （未识别到验证码，继续等待…）\n")
        left = int(deadline - time.time())
        print(f"    等待中… 剩余 {left}s", end="\r", flush=True)
        time.sleep(3)
    print("\n[!] 超时，未收到验证码。")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--addr"); ap.add_argument("--pass", dest="pwd")
    ap.add_argument("--timeout", type=int, default=900)
    a = ap.parse_args()
    if a.addr and a.pwd:
        addr, pwd, token = a.addr, a.pwd, login(a.addr, a.pwd)
        print(f"[*] 复用已有地址：{addr}")
    else:
        addr, pwd, token = new_account()
        print(f"[*] 已申请新地址：{addr}\n    密码：{pwd}（复用需带上）")
    print(f"\n=== 把下面这个地址填进 muse.ai 登录页 ===\n    {addr}\n")
    code = poll(token, a.timeout)
    sys.exit(0 if code else 1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[*] 已停止。")
