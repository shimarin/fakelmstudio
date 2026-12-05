# fakelmstudio

fakelmstudio is a small proxy that makes an OpenAI-compatible local inference server discoverable by [OpenCode](https://opencode.ai/) as an LM Studio model. It exposes a stable model ID, `lmstudio/current`, while forwarding chat requests to the model currently served by the backend.

This is useful when switching local inference engines or models without updating OpenCode's model selection each time. fakelmstudio is not LM Studio and does not run models itself.

## Features

- Synthesizes the LM Studio model discovery response for OpenCode.
- Detects the backend model ID, context size, and supported capabilities when available.
- Rewrites the stable model ID in chat requests to the backend's actual model ID.
- Relays streaming and non-streaming chat completions, including tool calls.
- Optionally routes OpenAI-compatible image requests to a separate image backend.
- Connects to backends over HTTP or Unix domain sockets.

## Requirements

- Python 3.10 or later and [aiohttp](https://docs.aiohttp.org/).
- A running inference server with an OpenAI-compatible chat completions API, such as llama-server or radiance.
- OpenCode for automatic LM Studio discovery.

Install aiohttp using your distribution's package manager or a Python virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install aiohttp
```

## Quick start

Start your inference server and load a model, then run the proxy from this directory. Set the backend URL to the address on which your server is actually listening:

```sh
python3 proxy.py --backend http://127.0.0.1:9931
```

The proxy listens on `127.0.0.1:1234` by default, the port OpenCode uses for LM Studio discovery. Select `lmstudio/current` in OpenCode, or set it as the default in `opencode.jsonc`:

```jsonc
{
  "model": "lmstudio/current"
}
```

Check discovery and backend metadata:

```sh
curl http://127.0.0.1:1234/api/v1/models
curl http://127.0.0.1:1234/health
```

`backend_reachable` in `/health` specifically checks the backend's `/health` endpoint; it may be false for a working server that does not implement that endpoint.

For a non-default proxy port, configure the LM Studio provider's base URL in OpenCode:

```jsonc
{
  "providers": {
    "lmstudio": {
      "settings": { "baseURL": "http://127.0.0.1:5000/v1" }
    }
  },
  "model": "lmstudio/current"
}
```

## Configuration

All options are command-line arguments; run `python3 proxy.py --help` for help.

| Option | Default | Description |
| --- | --- | --- |
| `--host ADDR` | `127.0.0.1` | Listen address; IPv4, IPv6 and hostnames are supported. |
| `--port PORT` | `1234` | Listen port. |
| `--backend URL` | `http://127.0.0.1:9931` | LLM backend URL or `unix:///path/to/socket`. |
| `--image-backend URL` | Disabled | Separate image backend URL or Unix socket. |
| `--model-id ID` | `current` | Model ID advertised to OpenCode. |
| `--display-name NAME` | Backend model ID | Display name advertised to OpenCode. |
| `--meta-ttl SEC` | `10` | Metadata cache lifetime in seconds. |

For example, use a Unix socket for the LLM backend and HTTP for an sd-server listening on port 12345. sd-server's default port is 1234, which conflicts with the proxy's default when both run on the same host, so change the port on the sd-server side:

```sh
python3 proxy.py \
  --backend unix:///path/to/llm.sock \
  --image-backend http://127.0.0.1:12345
```

Changing the backend address requires restarting the proxy. Model metadata is refreshed from the configured backend; it is cached for the TTL and the last successfully retrieved values are retained during backend outages. The proxy reads the first entry of `/v1/models`, with `/props` as a fallback for missing information. If vision or tool support cannot be detected, it advertises both as supported; the actual model may not support them.

## Image generation

With `--image-backend`, requests such as `/v1/images/generations` are forwarded to the image server instead of the LLM server. The image backend must support the relevant OpenAI-compatible Images API; fakelmstudio does not translate the request.

Image models are not discovered through the synthesized LM Studio response. To use one with OpenCode, register it explicitly, for example:

```jsonc
{
  "providers": {
    "sdserver": {
      "name": "Image server (via fakelmstudio)",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://127.0.0.1:1234/v1" },
      "models": {
        "sd-cpp-local": {
          "type": "image",
          "name": "Local image model",
          "capabilities": { "tools": false, "input": ["text", "image"], "output": ["image"] }
        }
      }
    }
  }
}
```

Use the model ID and capabilities appropriate for your image server. Including `"image"` in `capabilities.input` lets OpenCode's `generate_image` tool pass reference images (up to 8, local paths or URLs) when the server supports them. If no image backend is configured, image requests fall through to the LLM backend.

## systemd user service

On systems with systemd and `make`, `make install` copies the script to `~/.local/bin/fakelmstudio` and the unit to `~/.config/systemd/user/fakelmstudio.service`. Install aiohttp for the Python interpreter used by the service separately; a virtual environment activated in your shell is not automatically used by systemd.

The supplied unit uses the script defaults: the LLM backend is `http://127.0.0.1:9931` and the image backend is disabled. After installing, edit `ExecStart` in the installed unit if your setup differs, then reload and start it:

```sh
make install
# If needed, edit ~/.config/systemd/user/fakelmstudio.service
systemctl --user daemon-reload
systemctl --user enable --now fakelmstudio
```

Use `make status`, `make restart`, or `make stop` to manage the service. `make uninstall` disables the unit and removes the installed script and unit.

## Endpoints

| Endpoint | Behavior |
| --- | --- |
| `GET /api/v1/models` | Synthesized LM Studio discovery response. |
| `POST /v1/chat/completions` | Chat relay; replaces a missing model or the advertised model ID with the detected backend model ID. |
| `/v1/images/{action}` | Image backend relay when configured. |
| `GET /health` | Proxy status, backend reachability checks and cached metadata. |
| Other paths | Forwarded to the LLM backend, including `/v1/models`. |

## Security and limitations

The proxy has **no authentication or TLS**, and accepts request bodies without a size limit. Keep it bound to localhost unless access is protected by an appropriately configured firewall and a trusted authenticated TLS proxy. `--host ::` listens on both IPv6 and IPv4 where supported.

This is a discovery and HTTP relay, not a complete LM Studio implementation. Compatibility depends on the backend and OpenCode versions; unknown backend capabilities are advertised optimistically, and backend-specific APIs are simply forwarded.

## License

[MIT](LICENSE).
