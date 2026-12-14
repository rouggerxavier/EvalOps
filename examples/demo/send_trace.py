"""Send a local, provider-free example trace to EvalOps."""

import os

import evalops


@evalops.trace("support.lookup")
def lookup_order(order_ref: str) -> str:
    with evalops.span("order.lookup", type="tool_call") as lookup:
        lookup.set_io(input={"order_ref": order_ref}, output={"status": "in transit"})

    message = "Your sample order is in transit."
    with evalops.span("reply.format", type="chain") as reply:
        reply.set_io(input={"status": "in transit"}, output={"text": message})

    return message


if __name__ == "__main__":
    evalops.init(
        api_key=os.environ["EVALOPS_API_KEY"],
        api_url=os.environ.get("EVALOPS_API_BASE_URL", "http://127.0.0.1:8001/v1"),
        project=os.environ["EVALOPS_PROJECT"],
        environment="dev",
        service="sample-support",
    )
    print(lookup_order("demo-order-1042"))
    if not evalops.shutdown(timeout=10):
        raise SystemExit("The trace upload did not finish. Check the API connection and local SDK logs.")
