'use strict';
// The real client libraries against a real Redis and RabbitMQ. The other tests use fakes, so they pass whatever version
// of the clients is installed. Skipped unless LIVE_REDIS_URL / LIVE_RABBITMQ_HOST are set (Airframe's CI sets them).
const test = require('node:test');
const assert = require('node:assert');
const { createStore, memoryStore } = require('../store');
const { startConsumer, amqpUrl, EXCHANGE } = require('../events');

const until = async (fn) => {
  for (let i = 0; i < 300; i++) {
    if (await fn()) return;
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error('timed out');
};

test('redis: get, set, expiry, incr, del and close', { skip: !process.env.LIVE_REDIS_URL }, async () => {
  const store = await createStore({ REDIS_URL: process.env.LIVE_REDIS_URL });
  try {
    await until(() => store.mode() === 'redis');
    await store.del('live:k');
    await store.del('live:n');
    assert.strictEqual(await store.get('live:k'), null);
    await store.set('live:k', 'v', 1);
    assert.strictEqual(await store.get('live:k'), 'v');
    await until(async () => (await store.get('live:k')) === null);
    assert.strictEqual(await store.incr('live:n'), 1);
    assert.strictEqual(await store.incr('live:n'), 2);
    await store.del('live:n');
    assert.strictEqual(await store.get('live:n'), null);
  } finally {
    await store.close();
  }
});

test('rabbitmq: waits for the exchange, then evicts on a published event', { skip: !process.env.LIVE_RABBITMQ_HOST }, async () => {
  const env = {
    RABBITMQ_HOST: process.env.LIVE_RABBITMQ_HOST, RABBITMQ_USER: 'skyport', RABBITMQ_PASSWORD: 'p@ss/w',
    RABBITMQ_VHOST: 'flights',
  };
  const store = memoryStore();
  await store.set('boarding:AC123', 'x', 180);
  const retries = [];
  const consumer = startConsumer({ store, env, log: { log() {}, warn: (m) => retries.push(m) }, retryMs: 200 });
  let conn;
  try {
    await until(() => retries.length > 0); // no exchange yet: the bind is refused
    conn = await require('amqplib').connect(amqpUrl(env));
    const ch = await conn.createChannel();
    await ch.assertExchange(EXCHANGE, 'topic', { durable: true });
    await until(() => consumer.mode() === 'connected');
    ch.publish(EXCHANGE, 'flight.gate_changed', Buffer.from(JSON.stringify({ flight: 'AC123', type: 'GATE_CHANGED' })));
    await until(() => consumer.received() === 1);
    assert.strictEqual(await store.get('boarding:AC123'), null);
  } finally {
    await consumer.close();
    if (conn) await conn.close();
  }
});
