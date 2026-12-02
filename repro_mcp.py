import json, subprocess, sys, tempfile
from pathlib import Path

P = "2024-11-05"
def req(i, m):
    return (json.dumps({"jsonrpc":"2.0","id":i,"method":m,"params":{} if m=="tools/list" else {"protocolVersion":P,"capabilities":{},"clientInfo":{"name":"pytest","version":"1"}}})+"\n").encode()

fails = 0
for n in range(30):
    d = Path(tempfile.mkdtemp())
    proc = subprocess.run([sys.executable, "-m", "tidygate", "mcp"], input=req(1,"initialize")+req(2,"tools/list"), capture_output=True, cwd=d, timeout=90)
    ids = []
    for line in proc.stdout.decode("utf-8","replace").splitlines():
        line=line.strip()
        if line.startswith("{"):
            try: ids.append(json.loads(line).get("id"))
            except Exception: pass
    if 2 not in ids:
        fails += 1
        print(f"--- FAIL run {n}: ids={ids} rc={proc.returncode}")
        print("stderr:", proc.stderr.decode('utf-8','replace')[:1500])
print("fails", fails, "of 30")
