/**
 * 명령·결과 JSON의 형식 검증.
 *
 * 앱(② 폴링 클라이언트)과 이 Worker가 함께 쓰는 계약은 README의 "명령 API" 표와 같다.
 *   명령: { id, cmd, args, at }   결과: { id, cmd, ok, data, error, at }
 * 잘못된 요청은 저장하지 않고 400으로 돌려 이유를 알려 준다.
 */

export const ALLOWED_COMMANDS = [
  "open",
  "click",
  "type",
  "scroll",
  "eval",
  "state",
  "screenshot",
  "sleep",
  "wake",
  "standby",
  "resume",
] as const;

export type CommandName = (typeof ALLOWED_COMMANDS)[number];

/** 웹 조작 명령. 브라우저 안에서만 동작한다. */
export const WEB_COMMANDS: readonly CommandName[] = ["open", "click", "type", "scroll", "eval", "screenshot"];

/**
 * 전원·폴링 제어 명령(v0.4.0).
 *
 * `sleep`은 서비스를 끄지 않는다 — 화면 꺼짐 방지만 놓고 저빈도(30초) 폴링으로 들어가
 * 외부에서 `wake`를 계속 받을 수 있다. 완전 정지는 알림의 "중지"(ACTION_STOP)뿐이다.
 */
export const POWER_COMMANDS: readonly CommandName[] = ["sleep", "wake", "standby", "resume"];

/** 명령 id는 앱의 중복 실행 방지 키로도 쓰이므로 문자 집합을 좁혀 둔다. */
export const ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

export interface RelayCommand {
  id: string;
  cmd: CommandName;
  args: Record<string, unknown>;
  at: number;
}

export interface RelayResult {
  id: string;
  cmd: CommandName | null;
  ok: boolean;
  data: unknown;
  error: string | null;
  at: number;
}

export type Parsed<T> = { ok: true; value: T } | { ok: false; status: number; error: string };

export function isCommandName(value: unknown): value is CommandName {
  return typeof value === "string" && (ALLOWED_COMMANDS as readonly string[]).includes(value);
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function bad(error: string, status = 400): Parsed<never> {
  return { ok: false, status, error };
}

/**
 * `POST /cmd` 본문을 검증한다. `id`가 없으면 서버가 만든다(uuid).
 * 명령별 인자도 여기서 확인한다 — 앱이 곧바로 실행할 수 있는 형태만 큐에 넣는다.
 */
export function parseCommandInput(body: unknown, now: number): Parsed<RelayCommand> {
  if (!isPlainObject(body)) return bad("요청 본문이 JSON 객체가 아닙니다");

  const cmd = body.cmd ?? body.command;
  if (!isCommandName(cmd)) {
    return bad(`허용되지 않은 명령입니다 (${ALLOWED_COMMANDS.join(", ")})`);
  }

  const rawId = body.id ?? crypto.randomUUID();
  if (typeof rawId !== "string" || !ID_PATTERN.test(rawId)) {
    return bad("id는 영문·숫자·-·_ 1~64자여야 합니다");
  }

  const rawArgs = body.args ?? {};
  if (!isPlainObject(rawArgs)) return bad("args는 JSON 객체여야 합니다");

  const argError = validateArgs(cmd, rawArgs);
  if (argError) return bad(argError);

  return { ok: true, value: { id: rawId, cmd, args: rawArgs, at: now } };
}

/** 명령별 필수 인자. 앱도 같은 규칙으로 한 번 더 확인한다. */
/** `type`으로 넣을 수 있는 글자 수 상한. 폼 한 칸을 넘는 값은 거부한다. */
export const MAX_TYPE_TEXT_LENGTH = 10_000;
/** 스크롤 좌표 상한(px). 오타로 만든 거대한 값이 WebView를 붙잡지 않게 한다. */
export const MAX_SCROLL_COORDINATE = 1_000_000;
const SCROLL_BEHAVIORS = ["instant", "smooth", "auto"] as const;

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function isCoordinate(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= MAX_SCROLL_COORDINATE;
}

/** 명령별 필수 인자. 앱도 같은 규칙으로 한 번 더 확인한다. */
export function validateArgs(cmd: CommandName, args: Record<string, unknown>): string | null {
  switch (cmd) {
    case "open": {
      const url = args.url;
      if (typeof url !== "string" || url.trim().length === 0) return "open에는 url 문자열이 필요합니다";
      if (!/^https:\/\//i.test(url.trim())) return "open의 url은 https:// 로 시작해야 합니다";
      return null;
    }
    case "click": {
      const selector = args.selector;
      const hasSelector = isNonEmptyString(selector);
      const hasPoint = typeof args.x === "number" && typeof args.y === "number";
      if (!hasSelector && !hasPoint) return "click에는 selector 또는 x·y 좌표가 필요합니다";
      if (hasSelector && typeof selector === "string" && selector.length > 2_000) return "selector가 너무 깁니다";
      return null;
    }
    case "type": {
      const selector = args.selector;
      if (!isNonEmptyString(selector)) return "type에는 selector 문자열이 필요합니다";
      if (typeof selector === "string" && selector.length > 2_000) return "selector가 너무 깁니다";
      if (typeof args.text !== "string") return "type에는 text 문자열이 필요합니다";
      if ((args.text as string).length > MAX_TYPE_TEXT_LENGTH) {
        return `type의 text는 ${MAX_TYPE_TEXT_LENGTH}자까지 넣을 수 있습니다`;
      }
      if (args.submit !== undefined && typeof args.submit !== "boolean") return "type의 submit은 true/false여야 합니다";
      if (args.clear !== undefined && typeof args.clear !== "boolean") return "type의 clear는 true/false여야 합니다";
      return null;
    }
    case "scroll": {
      const hasSelector = isNonEmptyString(args.selector);
      if (hasSelector && typeof args.selector === "string" && args.selector.length > 2_000) {
        return "selector가 너무 깁니다";
      }
      const hasPoint = args.x !== undefined || args.y !== undefined;
      if (!hasSelector && !hasPoint) return "scroll에는 selector 또는 x·y 좌표가 필요합니다";
      if (hasPoint) {
        if (args.x !== undefined && !isCoordinate(args.x)) return "scroll의 x는 0 이상의 숫자여야 합니다";
        if (args.y !== undefined && !isCoordinate(args.y)) return "scroll의 y는 0 이상의 숫자여야 합니다";
      }
      if (args.behavior !== undefined && !(SCROLL_BEHAVIORS as readonly unknown[]).includes(args.behavior)) {
        return `scroll의 behavior는 ${SCROLL_BEHAVIORS.join("/")} 중 하나여야 합니다`;
      }
      return null;
    }
    case "eval": {
      const js = args.js;
      if (typeof js !== "string" || js.trim().length === 0) return "eval에는 js 문자열이 필요합니다";
      if (js.length > 200_000) return "js가 너무 큽니다";
      return null;
    }
    case "sleep": {
      if (args.standby !== undefined && typeof args.standby !== "boolean") return "sleep의 standby는 true/false여야 합니다";
      return null;
    }
    case "state":
    case "screenshot":
    case "wake":
    case "standby":
    case "resume":
      return null;
    default:
      return "허용되지 않은 명령입니다";
  }
}

/**
 * `POST /result` 본문을 검증한다. 앱이 보내는 `{ id, cmd, ok, data, error, at }`.
 * `data`는 자유 형식(문자열·객체·base64 등)이므로 여기서는 크기만 본다.
 */
export function parseResultInput(body: unknown, now: number, maxDataChars = 8_000_000): Parsed<RelayResult> {
  if (!isPlainObject(body)) return bad("요청 본문이 JSON 객체가 아닙니다");

  const id = body.id;
  if (typeof id !== "string" || !ID_PATTERN.test(id)) return bad("id가 올바르지 않습니다");

  if (typeof body.ok !== "boolean") return bad("ok는 true/false여야 합니다");

  const cmd = body.cmd ?? null;
  if (cmd !== null && !isCommandName(cmd)) return bad("cmd가 올바르지 않습니다");

  const data = body.data ?? null;
  const dataLength = JSON.stringify(data)?.length ?? 0;
  if (dataLength > maxDataChars) return bad("data가 너무 큽니다", 413);

  const rawError = body.error ?? null;
  if (rawError !== null && typeof rawError !== "string") return bad("error는 문자열이어야 합니다");

  return {
    ok: true,
    value: {
      id,
      cmd: cmd as CommandName | null,
      ok: body.ok,
      data,
      error: rawError,
      at: now,
    },
  };
}
