import type { ReactNode } from 'react';
import s from '../styles/composeChat.module.css';

/**
 * 底部大输入框（写文章 / 内容助手共用）：同一套样式、回车发送、右下角圆形 ↑。
 * hint 是左下角那行小字，由页面决定写什么（如「公众号 · Enter 成稿」/「Enter 提问」）。
 */
export function ComposeComposer({
  value,
  onChange,
  onSend,
  placeholder,
  ariaLabel,
  hint,
  disabled,
  sendLabel = '发送',
  minLength = 1,
  onFocusChange,
  trailing,
}: {
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  placeholder: string;
  ariaLabel: string;
  hint: string;
  disabled?: boolean;
  sendLabel?: string;
  minLength?: number;
  onFocusChange?: (focused: boolean) => void;
  /** 输入框底部栏右侧的附加控件（如字数输入），放在发送按钮左边 */
  trailing?: ReactNode;
}) {
  return (
    <div className={s.composerWrap}>
      <div className={s.composer}>
        <textarea
          className={s.input}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onFocus={() => onFocusChange?.(true)}
          onBlur={() => onFocusChange?.(false)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              if (!disabled && value.trim().length >= minLength) onSend();
            }
          }}
          placeholder={placeholder}
          aria-label={ariaLabel}
          rows={2}
        />
        <div className={s.composerBar}>
          <span className={s.hint}>{hint}</span>
          <span className={s.spacer} />
          {trailing}
          <button
            type="button"
            className={s.send}
            onClick={() => onSend()}
            disabled={disabled || value.trim().length < minLength}
            aria-label={sendLabel}
          >
            ↑
          </button>
        </div>
      </div>
    </div>
  );
}
