"""Call the existing Tree collaboration HTTP service on this machine."""

import argparse
import json
import math
import sys
import urllib.error
import urllib.request


class RequestError(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(opener, url, timeout, question=None):
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    if question is not None:
        request.data = json.dumps({"question": question}, ensure_ascii=False).encode("utf-8")
        request.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            with exc:
                body = json.load(exc)
        except (ValueError, OSError):
            body = {}
        detail = body.get("error") if isinstance(body, dict) else None
        message = f"{request.get_method()} 请求失败（HTTP {exc.code}）"
        if isinstance(detail, str) and detail:
            message += f"，{detail}"
        details = {}
        if exc.code == 504 and isinstance(body, dict) and body.get("status") == "timeout":
            details = {key: body[key] for key in ("status", "conversation_id", "agent_id", "stage_index")
                       if key in body}
        raise RequestError(message, **details) from exc
    except OSError as exc:
        if question is None:
            raise RequestError("无法访问本机 Tree 服务，请检查服务是否已启动及端口是否正确。") from exc
        raise RequestError("问答连接中断或超时，结果未知。服务可能仍在处理请求。") from exc
    except ValueError as exc:
        raise RequestError("服务响应无法解析为 JSON。") from exc
    if not isinstance(payload, dict):
        raise RequestError("服务响应不是 JSON 对象。")
    return payload


def ask_tree(question, port, timeout):
    base_url = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    health = request_json(opener, base_url + "/health", 5)
    backend = health.get("model_backend")
    if (
        health.get("status") != "ok"
        or health.get("agent_mode") != "multi"
        or health.get("configured_communication_topology") != "tree"
        or health.get("communication_topology_implemented") is not True
        or not isinstance(backend, str)
        or not backend
    ):
        raise RequestError(
            "本机服务未启用 Tree 协作，请检查 AGENT_MODE=multi 和 AGENT_COMMUNICATION_TOPOLOGY=tree。"
        )
    result = request_json(opener, base_url + "/ask", timeout, question)
    conversation_id = result.get("conversation_id")
    answer = result.get("answer")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise RequestError("问答响应缺少有效的 conversation_id。")
    if not isinstance(answer, str) or not answer.strip():
        raise RequestError("问答响应缺少有效的 answer。")
    payload = {"conversation_id": conversation_id, "answer": answer, "model_backend": backend}
    if result.get("status") == "needs_clarification":
        payload["status"] = "needs_clarification"
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--question", help="Question to submit as one argument")
    source.add_argument("--stdin", action="store_true", help="Read the UTF-8 question from stdin")
    parser.add_argument("--port", type=int, default=8000, help="Local service port (default: 8000)")
    parser.add_argument("--timeout", type=float, default=240, help="Network timeout for /ask in seconds")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a finite positive number")

    try:
        if args.stdin:
            question = sys.stdin.buffer.read().decode("utf-8-sig").strip()
        else:
            question = args.question.strip()
        if not question or len(question) > 10000:
            raise RequestError("请输入 1 到 10000 个字符的问题。")
        result = ask_tree(question, args.port, args.timeout)
    except UnicodeDecodeError:
        print(json.dumps({"error": "标准输入必须为 UTF-8 文本。"}), file=sys.stderr)
        return 1
    except RequestError as exc:
        print(json.dumps({"error": str(exc), **exc.details}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
