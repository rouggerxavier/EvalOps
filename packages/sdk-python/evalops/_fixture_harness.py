"""Agent loop executed inside the isolated child. Standard library only; every effect is a request on stdout."""
import json
import socket
import sys


def ask(**request):
    print(json.dumps(request), flush=True)
    line = sys.stdin.readline()
    if not line:
        raise SystemExit(3)  # the supervisor is gone: stop instead of running unattended
    return json.loads(line)


def has_route():
    """Connecting a UDP socket only looks up a route; no packet leaves the host."""
    for family, address in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((address, 9))
            return True
        except OSError:
            continue
    return False


def main():
    task = ask(type="ready", egress=has_route())
    messages, outputs = [{"role": "system", "content": task["initial_state"]}], []
    for turn in task["turns"]:
        messages.append({"role": "user", "content": turn})
        while True:
            reply = ask(type="model", messages=messages)
            messages.append({"role": "assistant", "content": reply})
            if "text" in reply:
                outputs.append(reply["text"])
                break
            messages.append({"role": "tool", "content": ask(type="tool", **reply["tool"])})
    print(json.dumps({"type": "done", "outputs": outputs}), flush=True)


if __name__ == "__main__":
    main()
