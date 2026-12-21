/**
 * Minimal PortOne V2 quickstart against localkpay (Node 20+ built-in fetch, zero dependencies).
 *
 * Run:
 *   uv run localkpay serve --port 8787
 *   node examples/node_portone_quickstart.mjs
 */

// 운영/실제 샌드박스 전환 시 이 1줄만 교체하세요:
// const BASE_URL = "https://api.portone.io";
const BASE_URL = process.env.PORTONE_BASE_URL ?? "http://localhost:8787";
const API_SECRET = process.env.PORTONE_API_SECRET ?? "test_portone_secret_localkpay";

const headers = {
  Authorization: `PortOne ${API_SECRET}`,
  "Content-Type": "application/json",
};

async function request(method, path, body) {
  const res = await fetch(`${BASE_URL}${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} ${path}: ${JSON.stringify(data)}`);
  }
  return data;
}

const paymentId = `po_${Date.now()}`;

// 1. 결제 사전 등록 (pre-register)
const pre = await request("POST", `/payments/${paymentId}/pre-register`, {
  totalAmount: 15000,
  taxFreeAmount: 0,
  currency: "KRW",
  orderName: "Node Quickstart 구독",
});
console.log("1. 사전 등록:", pre.status, pre.totalAmount);

// 2. 빌링키 즉시 결제
const paid = await request("POST", `/payments/${paymentId}/billing-key`, {
  billingKey: "bk_demo_ok",
  orderName: "Node Quickstart 구독",
  amount: { total: 15000, taxFree: 0 },
});
console.log("2. 빌링키 결제:", paid.payment.pgTxId);

// 3. 부분 취소 (5,000원)
const canceled = await request("POST", `/payments/${paymentId}/cancel`, {
  reason: "일부 환불 테스트",
  amount: 5000,
});
console.log("3. 부분 취소:", canceled.cancellation.status, canceled.cancellation.totalAmount);

// 4. 최종 결제 조회
const detail = await request("GET", `/payments/${paymentId}`);
console.log(
  `4. 최종 조회: status=${detail.status} total=${detail.amount.total} cancelled=${detail.amount.cancelled}`,
);
