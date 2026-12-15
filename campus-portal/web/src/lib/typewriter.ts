/** 逐字回放已收到的文本。
 *
 * 模型返回的 chunk 大小不均（有时几个字，有时几十字），直接按 chunk 刷新会
 * 「一堆一堆」地跳，看起来像卡顿。这里把已收到的文本按帧推进：平时 1–2 字/帧，
 * 积压多时自动加速，既保住逐字的观感，又不会让显示明显落后于实际生成。
 *
 * 用法：
 *   const typer = createTypewriter((shown) => setText(shown));
 *   onDelta: (chunk) => typer.feed(chunk);   // 收到增量
 *   typer.stop();                            // 结束或中止时停止
 */
export function createTypewriter(push: (shown: string) => void) {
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

  const tick = () => {
    handle = null;
    if (stopped || shown >= received.length) return;
    const pending = received.length - shown;
    // 积压越多追得越快：正常逐字，一次性来一大段时几帧内追平
    shown = Math.min(received.length, shown + Math.max(1, Math.floor(pending / 10)));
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
