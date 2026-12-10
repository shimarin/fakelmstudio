#!/usr/bin/env python3
"""fakelmstudio — OpenCode 用の LM Studio 偽装プロキシ。

OpenCode には固定ポート (既定 1234) + 固定モデルID (`current`) で見せ、
実体は裏のローカル推論エンジン (radiance / llama-server / Strata / Saber 等) へ中継する。

- `GET  /api/v1/models`       LM Studio ディスカバリ (合成レスポンス)
- `GET  /v1/models`           OpenAI 形式モデル一覧 + OpenRouter 形式メタデータ付加
- `POST /v1/chat/completions` OpenAI 形式中継 (model フィールド書き換え + SSE ストリーミング)
- `*    /v1/images/{action}`  画像生成中継 (--image-backend 指定時のみ。sd-server 等へ)
- `GET  /health`              プロキシ/バックエンド状態 (デバッグ用)
- その他                      透過中継 (catch-all)

コンテキストサイズ・モデル名・vision/tools はバックエンドから動的取得する:
  1. `/v1/models` の data[0] (radiance/Strata/Saber: max_model_len, capabilities)
  2. `/props`     の default_generation_settings.n_ctx (llama-server 系)
バックエンドダウン時は最後の成功値を保持する (OpenCode 側の「一時障害をまたいで
インベントリを維持する」挙動と揃える)。

設定はコマンドラインオプション (詳細は --help):
  --host          リッスンアドレス (IPv4/IPv6/ホスト名。既定 127.0.0.1)
  --port          リッスンポート   (既定 1234)
  --backend       バックエンド URL (既定 http://127.0.0.1:9931 = llama.cpp 既定ポート)
                  UNIX ドメインソケットも可: unix:///path/to/socket
  --image-backend 画像生成バックエンド URL (指定時のみ /v1/images/* を中継。
                  例: http://127.0.0.1:9602 = sd-server。unix:// も可)
  --model-id      OpenCode に見せるモデルID (既定 current)
  --display-name  表示名         (既定: バックエンドのモデルID)
  --meta-ttl      メタデータキャッシュ秒数 (既定 10)
"""

import argparse
import asyncio
import json
import socket
import time

from aiohttp import web, ClientSession, ClientTimeout, TCPConnector, UnixConnector

# main() がコマンドライン引数から設定する (ハンドラはモジュールグローバルを参照)
HOST = "127.0.0.1"
PORT = 1234
BACKEND = "http://127.0.0.1:9931"
BACKEND_SOCKET: str | None = None  # UDS 用のソケットパス (None = TCP)
IMAGE_BACKEND = ""  # 空 = 画像生成プロキシ無効
IMAGE_BACKEND_SOCKET: str | None = None
MODEL_ID = "current"
DISPLAY_NAME = ""
META_TTL = 10.0

# /v1/models の各モデルに付加する OpenRouter 形式の単価 (百万トークン辺り)。
# ローカル推論は無料なので 0。LibreChat の processModelData はこの形式
# (pricing + context_length) しか読まないため、これ付加で tokenConfig を
# 自動構築させられる (詳細は handle_v1_models の docstring)。
OPENROUTER_PRICING = {"prompt": "0", "completion": "0"}

# 中継しないホップバイホップヘッダ (content-length はストリーム時に aiohttp が再設定)
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


def parse_backend(backend: str) -> tuple[str, str | None]:
    """バックエンドURLをパースし、(base_url, socket_path) のタプルを返す。

    - `unix:///path/to/socket` 形式の場合: socket_path はソケットパス、
      base_url は `http://localhost` (プレースホルダホスト。中継時の
      Host ヘッダーになる。sd-server の origin チェックが localhost 以外を
      拒否するため localhost を使う。UnixConnector はホストを無視する)。
    - それ以外 (http://...): socket_path は None、base_url はそのまま。

    コネクタの作成はイベントループ内 (on_startup) で行う。
    """
    if backend.startswith("unix://"):
        socket_path = backend[len("unix://") :]
        if not socket_path:
            raise ValueError(f"invalid unix socket path: {backend!r}")
        # Host header for the relayed request: sd-server's origin check
        # rejects non-localhost Host values, so use "localhost" as the
        # placeholder authority (the UnixConnector ignores it anyway).
        return "http://localhost", socket_path
    return backend.rstrip("/"), None


class BackendMeta:
    """バックエンドメタデータの TTL キャッシュ。

    取得に成功したフィールドのみ更新し、失敗時は前回の値を保持する。
    初回から失敗の場合は空 (context=None, model_id=None) を返す。
    """

    FIELDS = ("model_id", "display_name", "context", "vision", "tools")

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._checked = 0.0
        self._data: dict = {}
        self._lock = asyncio.Lock()

    async def get(self, session: ClientSession) -> dict:
        async with self._lock:
            now = time.monotonic()
            if self._data and now - self._checked < self.ttl:
                return self._data
            fresh = await self._fetch(session)
            self._checked = now
            if fresh.get("model_id") or fresh.get("context") is not None:
                self._data = {
                    k: (v if v is not None else self._data.get(k)) for k, v in fresh.items()
                }
            return self._data

    async def _fetch(self, session: ClientSession) -> dict:
        meta = dict.fromkeys(self.FIELDS)
        timeout = ClientTimeout(total=5, connect=3)

        # 1) OpenAI 形式 /v1/models (radiance / Strata / Saber / vLLM)
        try:
            async with session.get(f"{BACKEND}/v1/models", timeout=timeout) as resp:
                if resp.status == 200:
                    data = (await resp.json()).get("data") or []
                    if data:
                        m = data[0]
                        meta["model_id"] = m.get("id")
                        for key in ("max_model_len", "context_length"):
                            v = m.get(key)
                            if isinstance(v, int) and v > 0:
                                meta["context"] = v
                                break
                        caps = m.get("capabilities") or {}
                        if isinstance(caps.get("tools"), bool):
                            meta["tools"] = caps["tools"]
                        if isinstance(caps.get("image"), bool):
                            meta["vision"] = caps["image"]
        except Exception:
            pass

        # 2) llama-server 形式 /props (llama-server / Strata / radiance)
        if meta["context"] is None or meta["model_id"] is None or meta["vision"] is None:
            try:
                async with session.get(f"{BACKEND}/props", timeout=timeout) as resp:
                    if resp.status == 200:
                        props = await resp.json()
                        if meta["context"] is None:
                            v = (props.get("default_generation_settings") or {}).get("n_ctx")
                            if isinstance(v, int) and v > 0:
                                meta["context"] = v
                        if meta["model_id"] is None:
                            alias = props.get("model_alias")
                            if alias:
                                meta["model_id"] = alias
                        if meta["vision"] is None:
                            mods = props.get("modalities") or {}
                            if isinstance(mods.get("vision"), bool):
                                meta["vision"] = mods["vision"]
            except Exception:
                pass

        return meta


async def handle_models(request: web.Request) -> web.Response:
    """LM Studio ディスカバリ。OpenCode は 30 秒ごとに叩いてハッシュを比較する。"""
    meta = await request.app["meta"].get(request.app["session"])
    display = DISPLAY_NAME or meta.get("model_id") or "Current Model"
    vision = meta.get("vision")
    tools = meta.get("tools")
    return web.json_response(
        {
            "models": [
                {
                    "type": "llm",
                    "key": MODEL_ID,
                    "display_name": display,
                    "loaded_instances": [],
                    "max_context_length": meta.get("context"),
                    "capabilities": {
                        # 検出不能時は README 決定通り true 固定 (楽観)
                        "vision": True if vision is None else vision,
                        "trained_for_tool_use": True if tools is None else tools,
                    },
                }
            ]
        }
    )


async def handle_v1_models(request: web.Request) -> web.Response:
    """GET /v1/models: バックエンドを透過中継しつつ、各モデルに OpenRouter 形式の
    pricing / context_length を付加する。

    LibreChat の fetchModels は /v1/models のレスポンスを OpenRouter 形式
    (data[].id + data[].pricing.{prompt,completion} + data[].context_length) で
    検証し (packages/api/src/utils/tokens.ts の inputSchema)、通れば
    processModelData が tokenConfig (モデル別文脈長・単価) を自動構築する。
    radiance 等は max_model_len しか返さず pricing が無いため、このままでは
    LibreChat が文脈長を自動決定できず、内蔵テーブルのモデル名部分一致
    (例: 'qwen' → 32000) に落ちる。ここで max_model_len を context_length へ
    写し、pricing=0 (ローカル推論は無料) を付加することで LibreChat 側の
    tokenConfig 手書き (librechat.yaml) を不要にする。

    付加は後方互換: 既存フィールド (id / max_model_len / capabilities 等) は
    保持し未知のフィールドを足すだけなので、OpenCode 等の他クライアントは
    影響を受けない (未知フィールドは無視される)。OpenCode のディスカバリは
    別の /api/v1/models (handle_models) を使うため無関係。

    バックエンド障害時は透過中継 (catch-all) と同じ 502 を返す。
    """
    session = request.app["session"]
    meta = await request.app["meta"].get(session)
    fallback_context = meta.get("context")

    timeout = ClientTimeout(total=5, connect=3)
    try:
        async with session.get(
            f"{BACKEND}/v1/models", timeout=timeout, allow_redirects=False
        ) as resp:
            body = await resp.read()
            status = resp.status
    except Exception as e:
        return web.json_response(
            {
                "error": {
                    "message": f"fakelmstudio: backend unreachable ({BACKEND}): {e}",
                    "type": "proxy_error",
                    "param": None,
                    "code": None,
                }
            },
            status=502,
        )

    if status != 200:
        # 非 200 はそのまま中継 (エラー構造を壊さない)
        return web.Response(status=status, body=body, content_type="application/json")

    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return web.Response(status=status, body=body, content_type="application/json")

    if isinstance(data, dict) and isinstance(data.get("data"), list):
        for m in data["data"]:
            if not isinstance(m, dict):
                continue
            # context_length: モデル自身の max_model_len / context_length を優先し、
            # 無ければ検出済みメタデータ (data[0 由来) にフォールバック
            ctx = m.get("max_model_len")
            if not (isinstance(ctx, int) and ctx > 0):
                ctx = m.get("context_length")
            if not (isinstance(ctx, int) and ctx > 0):
                ctx = fallback_context
            if isinstance(ctx, int) and ctx > 0:
                m["context_length"] = ctx
            # pricing: 未設定なら 0 (ローカル推論は無料)
            if not isinstance(m.get("pricing"), dict):
                m["pricing"] = dict(OPENROUTER_PRICING)

    return web.json_response(data)


async def handle_chat(request: web.Request) -> web.Response:
    """POST /v1/chat/completions: model 書き換え + ストリーミング中継。

    OpenCode は model: "<modelID>" (= "current") を送るが、radiance は未知の
    モデル名を 404 で拒否するため、バックエンドの実モデルIDへ書き換える。
    """
    session = request.app["session"]
    meta = await request.app["meta"].get(session)
    body = await request.read()

    backend_model = meta.get("model_id")
    if backend_model:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and (not data.get("model") or data.get("model") == MODEL_ID):
                data["model"] = backend_model
                body = json.dumps(data).encode()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            pass

    # 生成は数分かかり得るため total/sock_read タイムアウト無効
    timeout = ClientTimeout(total=None, connect=10, sock_read=None)
    try:
        async with session.post(
            f"{BACKEND}/v1/chat/completions",
            data=body,
            headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            response = web.StreamResponse(status=resp.status)
            response.content_type = resp.headers.get("Content-Type", "application/json")
            await response.prepare(request)
            try:
                async for chunk in resp.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, ConnectionError):
                # クライアント離脱。コンテキスト終了でバックエンド接続も閉じ、
                # エンジン側が生成を中断する。
                pass
            return response
    except Exception as e:
        return web.json_response(
            {
                "error": {
                    "message": f"fakelmstudio: backend unreachable ({BACKEND}): {e}",
                    "type": "proxy_error",
                    "param": None,
                    "code": None,
                }
            },
            status=502,
        )


async def handle_health(request: web.Request) -> web.Response:
    """デバッグ用: プロキシ状態 + バックエンド到達性 + 検出済みメタデータ。"""
    session = request.app["session"]
    meta = await request.app["meta"].get(session)
    reachable = False
    try:
        async with session.get(
            f"{BACKEND}/health", timeout=ClientTimeout(total=3, connect=2)
        ) as resp:
            reachable = resp.status == 200
    except Exception:
        pass
    image_reachable = False
    if IMAGE_BACKEND and "image_session" in request.app:
        try:
            async with request.app["image_session"].get(
                f"{IMAGE_BACKEND}/v1/models", timeout=ClientTimeout(total=3, connect=2)
            ) as resp:
                image_reachable = resp.status == 200
        except Exception:
            pass
    return web.json_response(
        {
            "status": "ok",
            "proxy": {"model_id": MODEL_ID, "backend": BACKEND, "host": HOST, "port": PORT},
            "backend_reachable": reachable,
            "image_backend": IMAGE_BACKEND or None,
            "image_backend_reachable": image_reachable if IMAGE_BACKEND else None,
            "meta": meta,
        }
    )


async def _relay(request: web.Request, backend: str, session_key: str = "session") -> web.Response:
    """指定バックエンドへ透過中継する共通処理。"""
    session = request.app[session_key]
    body = await request.read()
    url = backend + request.path
    if request.query_string:
        url += "?" + request.query_string
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    timeout = ClientTimeout(total=None, connect=10, sock_read=None)
    try:
        async with session.request(
            request.method,
            url,
            data=body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            response = web.StreamResponse(status=resp.status)
            for k, v in resp.headers.items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-type":
                    response.headers[k] = v
            response.content_type = resp.headers.get("Content-Type", "application/octet-stream")
            await response.prepare(request)
            try:
                async for chunk in resp.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, ConnectionError):
                pass
            return response
    except Exception as e:
        return web.json_response(
            {
                "error": {
                    "message": f"fakelmstudio: backend unreachable ({backend}): {e}",
                    "type": "proxy_error",
                    "param": None,
                    "code": None,
                }
            },
            status=502,
        )


async def handle_relay(request: web.Request) -> web.Response:
    """catch-all: 上記以外の全リクエストを LLM バックエンドへ透過中継する。"""
    return await _relay(request, BACKEND)


async def handle_image_relay(request: web.Request) -> web.Response:
    """画像生成エンドポイント (/v1/images/*) を画像バックエンドへ中継する。

    --image-backend 指定時のみルートが登録される。sd-server の
    /v1/images/generations 等は OpenAI Images API 互換なので変換不要。
    """
    return await _relay(request, IMAGE_BACKEND, "image_session")


def _make_connector(socket_path: str | None) -> TCPConnector | UnixConnector:
    """ソケットパスに基づいてコネクタを作成する (イベントループ内で呼び出す)。"""
    if socket_path:
        return UnixConnector(socket_path)
    return TCPConnector(limit=50)


async def on_startup(app: web.Application):
    # LLM バックエンド用セッション
    app["session"] = ClientSession(
        timeout=ClientTimeout(total=30, connect=5),
        connector=_make_connector(BACKEND_SOCKET),
    )
    # 画像バックエンド用セッション (--image-backend 指定時のみ)
    if IMAGE_BACKEND:
        app["image_session"] = ClientSession(
            timeout=ClientTimeout(total=30, connect=5),
            connector=_make_connector(IMAGE_BACKEND_SOCKET),
        )
    app["meta"] = BackendMeta(META_TTL)
    print(f"fakelmstudio: listening on {HOST}:{PORT}")
    print(f"fakelmstudio: backend={BACKEND} model_id={MODEL_ID!r} meta_ttl={META_TTL}s")
    if IMAGE_BACKEND:
        print(f"fakelmstudio: image_backend={IMAGE_BACKEND}")


async def on_cleanup(app: web.Application):
    await app["session"].close()
    if "image_session" in app:
        await app["image_session"].close()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="fakelmstudio",
        description=(
            "OpenCode 用の LM Studio 偽装プロキシ。固定ポート + 固定モデルID で "
            "OpenCode に見せ、実体はローカル推論エンジンへ中継する。"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        metavar="ADDR",
        help="リッスンアドレス。IPv4/IPv6/ホスト名を受け付ける (例: 127.0.0.1, ::1, ::, 0.0.0.0)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=1234,
        metavar="PORT",
        help="リッスンポート (LM Studio 既定)",
    )
    p.add_argument(
        "--backend",
        default="http://127.0.0.1:9931",
        metavar="URL",
        help=(
            "バックエンド推論エンジンの URL (既定は llama.cpp 既定ポート 9931)。"
            "UNIX ドメインソケットも可: unix:///path/to/socket"
        ),
    )
    p.add_argument(
        "--image-backend",
        default="",
        metavar="URL",
        help=(
            "画像生成バックエンドの URL (例: http://127.0.0.1:9602 = sd-server)。"
            "指定した場合のみ /v1/images/* を画像バックエンドへ中継する。"
            "UNIX ドメインソケットも可: unix:///path/to/socket"
        ),
    )
    p.add_argument(
        "--model-id",
        default="current",
        metavar="ID",
        help="OpenCode に見せるモデルID",
    )
    p.add_argument(
        "--display-name",
        default="",
        metavar="NAME",
        help="表示名 (未指定時はバックエンドのモデルID)",
    )
    p.add_argument(
        "--meta-ttl",
        type=float,
        default=10.0,
        metavar="SEC",
        help="バックエンドメタデータのキャッシュ秒数",
    )
    return p.parse_args()


def _create_listening_socket(host: str, port: int) -> socket.socket:
    """リッスン用ソケットを作成してバインドする。

    IPv6 の場合 `IPV6_V6ONLY=0` を設定し、`::` をデュアルスタック (IPv4+IPv6) にする。
    asyncio は既定で IPv6 バインド時に `IPV6_V6ONLY=1` を立てるため、`::` だと
    IPv4 接続を受け付けなくなる。OpenCode は既定で 127.0.0.1 (IPv4) につなぐため、
    `::` でリッスンしても IPv4 から届くようにここでのみソケットを自作する。
    (バインド後の V6ONLY 変更は Linux カーネルが Errno 22 で拒否するため、
    バインド前に設定する必要がある。)
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"cannot resolve host: {host!r}")
    family, socktype, proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(sockaddr)
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


def main():
    global HOST, PORT, BACKEND, BACKEND_SOCKET, IMAGE_BACKEND, IMAGE_BACKEND_SOCKET
    global MODEL_ID, DISPLAY_NAME, META_TTL
    args = parse_args()
    HOST = args.host
    PORT = args.port
    BACKEND, BACKEND_SOCKET = parse_backend(args.backend)
    if args.image_backend:
        IMAGE_BACKEND, IMAGE_BACKEND_SOCKET = parse_backend(args.image_backend)
    MODEL_ID = args.model_id
    DISPLAY_NAME = args.display_name
    META_TTL = args.meta_ttl

    # client_max_size=0 (無制限): aiohttp 既定の 1 MiB 上限は画像添付
    # (base64 で +33%) を持つリクエストで 413 になる。ローカルプロキシとして
    # 本体制限はバックエンドエンジン側の一任とする。
    app = web.Application(client_max_size=0)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    # 個別ルートは catch-all より先に登録すること (aiohttp は登録順にマッチ)
    app.router.add_get("/api/v1/models", handle_models)
    app.router.add_get("/v1/models", handle_v1_models)
    app.router.add_post("/v1/chat/completions", handle_chat)
    app.router.add_get("/health", handle_health)
    if IMAGE_BACKEND:
        # 画像生成エンドポイント (/v1/images/generations 等) を画像バックエンドへ
        app.router.add_route("*", "/v1/images/{action}", handle_image_relay)
    app.router.add_route("*", "/{path:.*}", handle_relay)
    # host/port を渡さず sock だけ渡すことで aiohttp は SockSite を作り、
    # 自作ソケットの IPV6_V6ONLY=0 (デュアルスタック) が維持される。
    sock = _create_listening_socket(HOST, PORT)
    web.run_app(app, sock=sock, print=lambda msg: print(msg, flush=True))


if __name__ == "__main__":
    main()
