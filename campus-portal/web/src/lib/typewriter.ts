/** 逐字回放已收到的文本。
 *
 * 模型返回的 chunk 大小不均（有时几个字，有时几十字），直接按 chunk 刷新会
 * 「一堆一堆」地跳，看起来像卡顿。这里把已收到的文本按「帧」推进：
 * 按字数分片，一片 ≈ 一帧，且限制最快「一秒两三行」的阅读速度（默认 24 字/秒，
 * 约两三行），让流式输出看起来是从容地打出来，而不是瞬间刷屏。
 *
 * 用法：
 *   const typer = createTypewriter((shown) => setText(shown));
 *   onDelta: (chunk) => typer.feed(chunk);   // 收到增量
 *   typer.stop();                            // 结束或中止时停止
 */
export function createTypewriter(push: (shown: string) => void, charsPerSecond = 24) {
  let received = '';
  let shown = 0;
  let handle: number | null = null;
  let stopped = false;

  const hasRaf =
    typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function';
  const schedule = (cb: () => void): number =>
    hasRaf ? window.requestAnimationFrame(cb) : window.setTimeout(cb, 16);
  const cancel = (id: number) => {
    if (hasRaf) window.cancelAnimationFrame(id);
    else window.clearTimeout(id);
  };

  // 每帧推进 perFrame 个字符：默认 24 字/秒（≈ 1 字/帧），约两三行阅读量；
  // 积压较多时按积压的 10% 加速追平，避免明显落后于实际生成
  const perFrame = Math.max(1, Math.round(charsPerSecond / 60));
  const tick = () => {
    handle = null;
    if (stopped || shown >= received.length) return;
    const pending = received.length - shown;
    const step = pending > perFrame * 12 ? Math.floor(pending / 10) : perFrame;
    shown = Math.min(received.length, shown + Math.max(1, step));
    push(received.slice(0, shown));
    if (shown < received.length) handle = schedule(tick);
  };

  return {
    feed(text: string) {
      received += text;
      if (handle === null && !stopped && shown < received.length) handle = schedule(tick);
    },
    stop() {
      stopped = true;
      if (handle !== null) cancel(handle);
      handle = null;
    },
  };
}
