"""The real client libraries against a real MongoDB and RabbitMQ. The other tests use fakes, so they pass whatever version of
pymongo and pika is installed. Skipped unless LIVE_MONGODB_URI and LIVE_RABBITMQ_HOST are set (Airframe's CI sets them)."""
import json
import os
import time
import unittest

from baggage import BaggageStore, connect
from events import EXCHANGE, Consumer, amqp_url

MONGODB_URI, RABBITMQ_HOST = os.environ.get("LIVE_MONGODB_URI"), os.environ.get("LIVE_RABBITMQ_HOST")


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


@unittest.skipUnless(MONGODB_URI and RABBITMQ_HOST, "LIVE_MONGODB_URI and LIVE_RABBITMQ_HOST are not set")
class Live(unittest.TestCase):
    def test_events_from_the_broker_reach_mongodb(self):
        import pika
        db = connect(MONGODB_URI)
        db.client.drop_database(db.name)
        self.addCleanup(db.client.close)
        store = BaggageStore(db)
        env = {"RABBITMQ_HOST": RABBITMQ_HOST, "RABBITMQ_USER": "skyport", "RABBITMQ_PASSWORD": "p@ss/w",
               "RABBITMQ_VHOST": "flights"}
        conn = pika.BlockingConnection(pika.URLParameters(amqp_url(env)))
        self.addCleanup(conn.close)
        ch = conn.channel()
        ch.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
        consumer = Consumer(store, env, retry_s=0.2)
        consumer.start()
        self.addCleanup(consumer.stop)
        until(lambda: consumer.state == "connected")
        for gate, kind in (("A1", "SCHEDULED"), ("B7", "GATE_CHANGED")):
            body = json.dumps({"flight": "AC123", "gate": gate, "type": kind, "occurredAt": "2026-09-26T00:00:00Z"})
            ch.basic_publish(exchange=EXCHANGE, routing_key="flight." + kind.lower(), body=body)
        until(lambda: consumer.received == 2)
        self.assertEqual(store.flight("AC123")["carousel"], 2)
        self.assertEqual([(m["from_gate"], m["to_gate"]) for m in store.reroutes()], [("A1", "B7")])


if __name__ == "__main__":
    unittest.main()
