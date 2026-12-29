#!/usr/bin/env bash
set -euo pipefail
work="$(mktemp -d)"
cleanup() {
  if [[ -n "${server_pid:-}" ]]; then kill "$server_pid" 2>/dev/null || true; fi
  rm -rf -- "$work"
}
trap cleanup EXIT
download() {
  curl --fail --silent --show-error --location --retry 2 --max-time 240 "$1" -o "$work/$2"
  echo "$3  $work/$2" | sha256sum --check
}
download https://github.com/ggml-org/llama.cpp/releases/download/b13801/llama-b13801-bin-ubuntu-x64.tar.gz \
  llama.tar.gz 55a4deab44cd11f9543c1f081e48155137dcc11d4a887116a86aa85b0e85b48f
tar -xzf "$work/llama.tar.gz" -C "$work"
server="$(find "$work" -type f -name llama-server -print -quit)"
test -x "$server"
download https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF/resolve/main/qwen2.5-coder-1.5b-instruct-q4_k_m.gguf \
  model.gguf cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046
export LD_LIBRARY_PATH="$(dirname "$server"):${LD_LIBRARY_PATH:-}"
"$server" -m "$work/model.gguf" --host 127.0.0.1 --port 8099 -t 4 -np 1 -c 12288 \
  --alias qwen2.5-coder-1.5b >"$work/llama.log" 2>&1 &
server_pid=$!
for i in {1..60}; do
  if curl -fs http://127.0.0.1:8099/health >/dev/null; then break; fi
  if ! kill -0 "$server_pid"; then tail -30 "$work/llama.log"; exit 1; fi
  sleep 1
done
curl -fsS http://127.0.0.1:8099/health
case "${EXPERIMENT:-challenge}" in
  challenge) uv run --locked python -m bench.challenge --local-api ;;
  order) uv run --locked python -m bench.order ;;
  context) uv run --locked python -m bench.run --local-api ;;
  *) echo "Unknown experiment" >&2; exit 2 ;;
esac
