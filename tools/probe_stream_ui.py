"""临时联调脚本：通过前端接口跑一次 dry-run，观察表格是否边跑边长。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8777"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if data else "GET")
    with opener.open(req, timeout=30) as r:
        return json.loads(r.read().decode())


payload = {
    "keyword": "iPhone 13 128G",
    "price_min": "1200", "price_max": "1400",
    "sort": "综合", "time": "最新", "order": "", "checks": [],
    "max_send": 3, "max_scan": 8, "max_pages": 1, "template": "",
    "dry_run": True,
    "dedupe_seller": False,
}
print("start:", call("/api/start", payload))

last = -1
for i in range(20):
    time.sleep(8)
    d = call("/api/status")
    r = d.get("result") or {}
    s = r.get("summary") or {}
    rows = r.get("rows") or []
    if len(rows) != last:
        print(f"  t+{(i+1)*8:>3}s  running={d['running']}  表格 {len(rows)} 行  "
              f"partial={r.get('partial')}  扫描={s.get('扫描')}  "
              f"最新={rows[-1]['status'] if rows else '-'}")
        last = len(rows)
    if not d["running"]:
        print("  结束:", d.get("error") or r.get("summary", {}).get("停止原因"))
        break

print("\n最后几行:")
for row in (r.get("rows") or []):
    print(f"  {row['status']:<8} {row['price']} {row['seller_name'] or '(无名)':<16} {row['title'][:24]}")
