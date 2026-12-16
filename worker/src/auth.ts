/**
 * Bearer 토큰 인증.
 *
 * - 토큰 원문은 Worker secret(`RELAY_TOKEN`)에만 있고 코드·저장소에는 없다.
 * - 비교는 길이 차이로 정보가 새지 않도록 양쪽을 SHA-256으로 접은 뒤 고정 길이로 XOR 비교한다
 *   (`===` 비교는 앞에서부터 다른 지점에서 빨리 끝나 타이밍으로 접두사를 알 수 있다).
 */

const BEARER_PATTERN = /^Bearer[ \t]+(\S+)$/i;

/** `Authorization: Bearer <token>` 헤더에서 토큰만 뽑는다. 형식이 다르면 null. */
export function extractBearerToken(header: string | null | undefined): string | null {
  if (!header) return null;
  const match = BEARER_PATTERN.exec(header.trim());
  return match ? match[1] : null;
}

/**
 * 길이가 같은 두 바이트 배열을 고정 시간에 비교한다.
 * (Node·Workers 양쪽에 있는 WebCrypto만 쓰고, 입력 길이는 해시라서 드러나지 않는다)
 */
export async function timingSafeEqual(a: string, b: string): Promise<boolean> {
  const encoder = new TextEncoder();
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b)),
  ]);
  const left = new Uint8Array(digestA);
  const right = new Uint8Array(digestB);
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) diff |= left[i] ^ right[i];
  return diff === 0;
}

/**
 * 요청이 유효한 Bearer 토큰을 가졌는지 본다.
 * `RELAY_TOKEN`이 비어 있으면(설정 실수) 어떤 요청도 통과시키지 않는다 — 열린 중계를 막는다.
 */
export async function isAuthorized(request: Request, relayToken: string | undefined): Promise<boolean> {
  const expected = (relayToken ?? "").trim();
  if (expected.length === 0) return false;
  const presented = extractBearerToken(request.headers.get("authorization"));
  if (presented === null) return false;
  return timingSafeEqual(presented, expected);
}
