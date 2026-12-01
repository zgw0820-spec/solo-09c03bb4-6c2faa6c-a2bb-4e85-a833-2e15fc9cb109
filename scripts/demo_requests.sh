#!/usr/bin/env bash
# 可试跑的 API 请求演示。先启动服务：
#   docker compose up --build        # 代理在 http://localhost:8080
# 然后执行：bash scripts/demo_requests.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8080}"
pp() { python3 -m json.tool 2>/dev/null || cat; }
pub() { # pub <team> <json-rules>
  curl -s -X PUT "$BASE/__admin__/teams/$1/rules" \
    -H 'Content-Type: application/json' -d "$2"
}

echo "== 0. 健康检查 =="
curl -s "$BASE/__admin__/healthz" | pp

echo "== 1. team-a 发布：/api/v1 前缀 + /health 精确 -> alpha =="
pub team-a '{"rules": [
  {"path": "/api/v1", "match": "prefix", "backend": "alpha"},
  {"path": "/health", "match": "exact",  "backend": "alpha"}]}' | pp

echo "== 2. team-b 发布：/shop 前缀 -> beta（路径未被认领，允许）=="
pub team-b '{"rules": [{"path": "/shop", "match": "prefix", "backend": "beta"}]}' | pp

echo "== 3. 转发：/api/v1/users?limit=2 -> alpha =="
curl -s "$BASE/api/v1/users?limit=2" | pp

echo "== 4. 转发：/shop/item/42 -> beta =="
curl -s "$BASE/shop/item/42" | pp

echo "== 5. 未被任何规则认领的路径 -> 404 =="
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/nowhere"

echo "== 6. 冲突：team-c 抢 team-a 的 /api/v1 前缀 -> 409 整批退回 =="
pub team-c '{"rules": [{"path": "/api/v1", "match": "prefix", "backend": "gamma"}]}' | pp

echo "== 7. team-c 改发根前缀 / -> gamma：允许（/api/v1、/shop 等更深规则不受影响）=="
pub team-c '{"rules": [{"path": "/", "match": "prefix", "backend": "gamma"}]}' | pp

echo "== 8. 未认领路径现在归 team-c 的根前缀 -> gamma =="
curl -s "$BASE/anything/else" | pp

echo "== 9. 冲突：team-d 发 /cdn 前缀 -> 409（/cdn 原先经根前缀归 team-c）=="
RESP=$(pub team-d '{"rules": [{"path": "/cdn", "match": "prefix", "backend": "beta"}]}')
echo "$RESP" | pp

echo "== 10. 用 409 返回的可复现路径发 GET：去向未变，仍是 gamma =="
PROBE=$(echo "$RESP" | python3 -c "import sys,json;print(json.load(sys.stdin)['conflicts'][0]['path'])")
echo "GET $PROBE ->"
curl -s "$BASE$PROBE" | pp

echo "== 11. team-a 把自己的 /api/v1 改投 beta 后端：自己的流量，允许 =="
pub team-a '{"rules": [
  {"path": "/api/v1", "match": "prefix", "backend": "beta"},
  {"path": "/health", "match": "exact",  "backend": "alpha"}]}' | pp
curl -s "$BASE/api/v1/users" | pp

echo "== 12. 当前全部规则 =="
curl -s "$BASE/__admin__/rules" | pp

# ==================== 制品下载 / 续传 / 截断 ====================
WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT
ART="/artifacts/release.tar.gz"

echo
echo "== 13. 发布制品路由：/artifacts 前缀 -> artifacts 后端 =="
# 演示环境里 team-c 此前发布了根前缀 /；先清空它，避免跨团队冲突 409。
pub team-c '{"rules": []}' >/dev/null
pub team-art '{"rules": [{"path": "/artifacts", "match": "prefix", "backend": "artifacts"}]}' | pp

echo
echo "== 14. 整包下载 gzip 制品：Content-Encoding/ETag/Content-Digest 原样保留 =="
curl -s -D "$WORKDIR/headers-full.txt" -o "$WORKDIR/full.gz" "$BASE$ART"
grep -iE 'HTTP/|content-encoding|etag|content-digest|content-length|accept-ranges' \
  "$WORKDIR/headers-full.txt"
file "$WORKDIR/full.gz" 2>/dev/null || true
FULL_SHA=$(sha256sum "$WORKDIR/full.gz" | cut -d' ' -f1)
echo "整包 sha256: $FULL_SHA"

echo
echo "== 15. 单段 Range 续取：206 + Content-Range（合法 206 不会被转成 502）=="
SIZE=$(grep -i '^content-length:' "$WORKDIR/headers-full.txt" | tr -d '\r' | awk '{print $2}')
MID=$((SIZE / 2))
curl -s -D "$WORKDIR/h1.txt" -o "$WORKDIR/part1" \
  -H "Range: bytes=0-$((MID - 1))" "$BASE$ART"
grep -iE 'HTTP/|content-range|content-length' "$WORKDIR/h1.txt"
curl -s -D "$WORKDIR/h2.txt" -o "$WORKDIR/part2" \
  -H "Range: bytes=$MID-" "$BASE$ART"
grep -iE 'HTTP/|content-range|content-length' "$WORKDIR/h2.txt"
cat "$WORKDIR/part1" "$WORKDIR/part2" > "$WORKDIR/resumed.gz"
RESUMED_SHA=$(sha256sum "$WORKDIR/resumed.gz" | cut -d' ' -f1)
echo "续传拼接 sha256: $RESUMED_SHA"
[ "$FULL_SHA" = "$RESUMED_SHA" ] && echo "OK: 206 拼回的整包与一次性下载字节完全一致" \
  || echo "FAIL: 续传拼接结果不一致"

echo
echo "== 16. If-Range 续取：ETag 仍是当前版本 -> 206 =="
ETAG=$(grep -i '^etag:' "$WORKDIR/headers-full.txt" | tr -d '\r' | awk '{print $2}')
curl -s -o /dev/null -D - -H "Range: bytes=0-99" -H "If-Range: $ETAG" "$BASE$ART" \
  | grep -iE 'HTTP/|content-range'

echo
echo "== 17. If-Range 换版：旧 ETag 不匹配 -> 200 新整包（客户端收下新版本）=="
curl -s -D "$WORKDIR/h3.txt" -o "$WORKDIR/v2.gz" \
  -H "Range: bytes=0-99" -H "If-Range: $ETAG" "$BASE$ART?version=2"
grep -iE 'HTTP/|etag|content-range' "$WORKDIR/h3.txt"
echo "（响应中无 Content-Range 即代表源站忽略了 Range、回了完整 200）"

echo
echo "== 18. 分块传输：?chunked=1 无 Content-Length，下游 Transfer-Encoding: chunked =="
curl -s -D - -o "$WORKDIR/chunked.gz" "$BASE$ART?chunked=1" \
  | grep -iE 'HTTP/|transfer-encoding|content-length'
[ "$(sha256sum "$WORKDIR/chunked.gz" | cut -d' ' -f1)" = "$FULL_SHA" ] \
  && echo "OK: 分块传输重组后的字节与定长整包一致"

echo
echo "== 19. 源站提前断开（定长截断 ?truncate=128）：客户端识别为下载失败 =="
: > "$WORKDIR/truncated"  # 预置空文件，避免连接被 RST 时 curl 未建文件
set +e
curl -s -S -D "$WORKDIR/h-trunc.txt" -o "$WORKDIR/truncated" "$BASE$ART?truncate=128"
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  echo "curl 退出码 $RC（CURLE_PARTIAL_FILE=18）：客户端已识别传输未完成"
else
  echo "未预期：curl 竟返回成功"
fi
DECLARED=$(grep -i '^content-length:' "$WORKDIR/h-trunc.txt" | tr -d '\r' | awk '{print $2}')
GOT=$(wc -c < "$WORKDIR/truncated" 2>/dev/null || echo 0)
echo "实际收到 $GOT 字节，声明长度 $DECLARED；$GOT < $DECLARED 即截断可被检测"
echo
echo "== 20. 源站提前断开（分块截断 ?chunked=1&truncate=128）：缺 chunk 结束帧 =="
set +e
curl -s -S -o /dev/null "$BASE$ART?chunked=1&truncate=128"
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  echo "curl 退出码 $RC：分块流缺少结束帧，下载失败可识别"
else
  echo "未预期：curl 竟返回成功"
fi
