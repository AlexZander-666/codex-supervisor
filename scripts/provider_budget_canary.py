"""Exercise repeated real HTTP 429s across fresh IDs and restart in an isolated namespace."""
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import json
import sys
import time

from fault_canary import LocalProvider, Namespace, TaskStatus, complete, digest


class Provider(LocalProvider):
    def do_GET(self):
        if self.path == "/health" and self.server.healthy:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"provider ready")
            return
        super().do_GET()


def main(root):
    ns = Namespace(root, SHARED_FAILURE_LIMIT=2, SHARED_FAILURE_SECONDS=60)
    root = ns.root
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
            provider.calls = []
            provider.healthy = False
            Thread(target=provider.serve_forever, daemon=True).start()
            port = provider.server_port
            leader, _ = ns.start()
            tickets = []
            for name in ("new-order-1", "new-order-2"):
                ns.submit(name, f"http {name} {port}", retry_policy={"max_attempts":1,"max_retry_elapsed":60})
                task = ns.task_id(name)
                tickets.append(task)
                ns.status(task, TaskStatus.EXHAUSTED)
            ns.submit("new-id-3", "sleep done 0.02")
            blocked = ns.task_id("new-id-3")
            ns.submit("other-provider", "sleep independent 0.02", channel="clean-b")
            other = ns.task_id("other-provider")
            complete(ns, other)
            leader.kill()
            leader.wait(3)
            ns.start()
            time.sleep(1.15)
            assert ns.store.get_task(blocked).lease_epoch == 0 and len(provider.calls) == 2
            row, = ns.rows("SELECT * FROM provider_faults WHERE channel='codex'")
            assert row["failure_count"] == row["count_limit"] == 2
            # The read-only endpoint now reports a changed provider condition.
            provider.healthy = True
            c = HTTPConnection("127.0.0.1",port)
            c.request("GET", "/health")
            response = c.getresponse()
            assert response.status == 200 and response.read() == b"provider ready"
            c.close()
            receipt = root/"provider-health.json"
            receipt.write_text(json.dumps({"channel":row["channel"],"reason":row["reason"],
                                "last_failure_at":row["last_at"],"observed_at":time.time(),
                                "provider_status":"recovered","source":f"http://127.0.0.1:{port}/health"}))
            assert ns.store.clear_provider_fault(receipt, digest(receipt))
            complete(ns, blocked)
            ns.submit("send",f"send native-unknown {port}",external_delivery=True)
            sent = ns.task_id("send")
            ns.status(sent, TaskStatus.UNKNOWN_DELIVERY)
            ns.submit("new-command-id",f"send native-unknown {port}",external_delivery=True)
            assert ns.task_id("new-command-id") == sent
            assert sum(path == "/native-unknown" for path, _ in provider.calls) == 1
            evidence = {"when":time.time(),"status":"PASS","original_tickets":tickets,"blocked_ticket":blocked,
                        "healthy_lane_ticket":other,"unknown_ticket":sent,"HTTP_calls":provider.calls,
                        "retained_budget_after_restart":row,"provider_health_sha256":digest(receipt),
                        "attempts":ns.evidence([*tickets,other,blocked,sent])}
            (root/"result.json").write_text(json.dumps(evidence,indent=2))
            provider.shutdown()
    finally:
        ns.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
