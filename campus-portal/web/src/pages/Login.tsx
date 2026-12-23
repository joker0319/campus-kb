import { useEffect, useState, type CSSProperties, type FormEvent } from 'react';
import { requestAuthCode, verifyAuthCode, type SessionUser } from '../lib/auth';
import { BrandMark } from '../components/BrandMark';
import s from '../styles/login.module.css';

const D = (v: string) => ({ '--d': v }) as CSSProperties;
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** 登录页：风格与首页一致（纸墨 + 氛围层 + 入场编排），邮箱 + 6 位验证码。 */
export default function Login({
  from,
  onLogin,
}: {
  /** 登录成功后要回到的地址（默认首页） */
  from?: string;
  onLogin: (user: SessionUser) => void;
}) {
  const [run] = useState(() => !window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  const [on, setOn] = useState(run);
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [devCode, setDevCode] = useState<string | null>(null);
  const [cooldown, setCooldown] = useState(0);
  const [sending, setSending] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!run) return;
    const t = window.setTimeout(() => setOn(false), 2200);
    return () => window.clearTimeout(t);
  }, [run]);

  // 重发倒计时
  useEffect(() => {
    if (cooldown <= 0) return;
    const t = window.setInterval(() => setCooldown((v) => Math.max(0, v - 1)), 1000);
    return () => window.clearInterval(t);
  }, [cooldown]);

  const emailOk = EMAIL_RE.test(email.trim());

  const sendCode = async () => {
    if (!emailOk || sending || cooldown > 0) return;
    setError('');
    setSending(true);
    try {
      const res = await requestAuthCode(email.trim());
      setDevCode(res.devCode ?? null);
      setCooldown(res.cooldown ?? 60);
    } catch (err) {
      setError(err instanceof Error ? err.message : '验证码发送失败，请稍后重试');
    } finally {
      setSending(false);
    }
  };

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!emailOk) {
      setError('请输入正确的邮箱地址');
      return;
    }
    if (!/^\d{4,8}$/.test(code.trim())) {
      setError('请输入 6 位验证码');
      return;
    }
    setError('');
    setVerifying(true);
    try {
      const user = await verifyAuthCode(email.trim(), code.trim());
      onLogin(user);
      window.location.hash = from && from !== '#/login' ? from : '#/';
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败，请重试');
    } finally {
      setVerifying(false);
    }
  };

  return (
    <div className={s.page} data-run={on ? 'true' : 'false'}>
      <div className={s.bg} aria-hidden="true">
        <div className={s.bgAurora} />
        <div className={s.bgGrid} />
        <div className={s.bgNoise} />
      </div>

      <header className={s.top}>
        <a className={`${s.brand} ${s.in}`} style={D('0s')} href="#/" aria-label="首页">
          <span className={s.brandDot} />
          RAG 知识库 · 资料库查询
        </a>
        <nav className={`${s.nav} ${s.in}`} style={D('.08s')} aria-label="主导航">
          <a href="#/archive">往期推文</a>
          <a href="#/desk">校稿台</a>
          <a href="#/">返回首页</a>
        </nav>
      </header>

      <main className={s.main}>
        <section className={s.hero}>
          <div className={s.copy}>
            <div className={`${s.markSlot} ${s.in}`} style={D('.06s')}>
              <BrandMark size={136} />
              <div className={s.markCopy}>
                <p className={s.markKicker}>YOUR AGENT ASSISTANT</p>
                <p className={s.markTitle}>
                  你的 <span>Agent 助手</span>
                </p>
                <p className={s.markDesc}>
                  写文章、查规范、翻档案，问一句就出发。
                  <br />
                  回答给出处，查不到就直说不知道。
                </p>
              </div>
            </div>
          </div>

          <div className={`${s.cardWrap} ${s.in}`} style={D('.3s')}>
            <form className={s.card} onSubmit={(e) => void submit(e)} aria-label="邮箱登录">
              <div className={s.cardHead}>
                <h2 className={s.cardTitle}>登录</h2>
                <span className={s.cardHint}>EMAIL · VERIFY CODE</span>
              </div>

              <div className={s.field}>
                <label className={s.label} htmlFor="login-email">
                  邮箱
                </label>
                <input
                  id="login-email"
                  className={s.input}
                  type="email"
                  autoComplete="email"
                  placeholder="name@example.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  disabled={verifying}
                />
              </div>

              <div className={s.field}>
                <label className={s.label} htmlFor="login-code">
                  验证码
                </label>
                <div className={s.codeRow}>
                  <input
                    id="login-code"
                    className={s.input}
                    type="text"
                    inputMode="numeric"
                    maxLength={6}
                    autoComplete="one-time-code"
                    placeholder="6 位数字"
                    value={code}
                    onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
                    disabled={verifying}
                  />
                  <button
                    type="button"
                    className={s.send}
                    onClick={() => void sendCode()}
                    disabled={!emailOk || sending || cooldown > 0}
                  >
                    {cooldown > 0 ? `${cooldown}s 后重发` : sending ? '发送中…' : '获取验证码'}
                  </button>
                </div>
              </div>

              {devCode && (
                <div className={s.devCode} role="status">
                  开发环境验证码 <b>{devCode}</b>
                  <span>（正式环境不会显示）</span>
                </div>
              )}

              {error && (
                <p className={s.error} role="alert">
                  {error}
                </p>
              )}

              <button type="submit" className={s.submit} disabled={verifying}>
                {verifying ? '验证中…' : '登录并继续'}
              </button>

              <p className={s.footNote}>
                还没有账号？邮箱验证即自动创建。
                <br />
                <a href="#/archive">先去看看往期推文</a>
              </p>
            </form>
          </div>
        </section>
      </main>

      <footer className={s.foot}>
        <span>RAG 知识库 · Agent 助手 · 面向微信公众号内容</span>
        <span>规范与往期推文均可溯源 · 校稿是其中一项能力</span>
      </footer>
    </div>
  );
}
