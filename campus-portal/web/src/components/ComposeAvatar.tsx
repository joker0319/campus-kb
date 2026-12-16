import s from '../styles/composeChat.module.css';

/** 首屏墨点助手（写文章 / 内容助手共用）：大圆底座 + 呼吸/眨眼/聚焦眼神光。 */
export function ComposeAvatar() {
  return (
    <div className={s.avatar} aria-hidden="true">
      <svg viewBox="10 6 44 54" width="96" height="96" focusable="false">
        <g className={s.petBreathe}>
          <line
            x1="32"
            y1="23"
            x2="32"
            y2="13"
            stroke="var(--brand)"
            strokeWidth="2.4"
            strokeLinecap="round"
            opacity="0.55"
          />
          <circle cx="32" cy="10.6" r="2.9" fill="var(--brand)" />
          <path
            fill="var(--ink)"
            d="M32 22c8.2 0 15.2 7 16.4 17C49.6 49 41.4 57 32 57S14.4 49 15.6 39C16.8 29 23.8 22 32 22Z"
          />
          <g className={s.petEyes}>
            <ellipse
              className={s.eyeWhite}
              fill="var(--surface)"
              cx="25.6"
              cy="37"
              rx="5.1"
              ry="5.7"
            />
            <ellipse
              className={s.eyeWhite}
              fill="var(--surface)"
              cx="38.4"
              cy="37"
              rx="5.1"
              ry="5.7"
            />
            <circle className={s.pupil} fill="var(--ink)" cx="25.6" cy="37.6" r="2.35" />
            <circle className={s.pupil} fill="var(--ink)" cx="38.4" cy="37.6" r="2.35" />
            {/* 聚焦时的眼神光：平时透明，聚焦后亮起 */}
            <circle className={s.spark} cx="27" cy="36" r="1.05" />
            <circle className={s.spark} cx="39.8" cy="36" r="1.05" />
          </g>
          <path
            fill="none"
            stroke="var(--surface)"
            strokeWidth="1.9"
            strokeLinecap="round"
            opacity="0.9"
            d="M28.6 47.2q3.4 2.6 6.8 0"
          />
        </g>
      </svg>
    </div>
  );
}

/** 标题：`今天想` + 场景词 + 呼吸问号。两个页面只换场景词。 */
export function ComposeTitle({ scene }: { scene: string }) {
  return (
    <h1 className={s.title}>
      今天想{scene}
      <span className={s.blink}>？</span>
    </h1>
  );
}
