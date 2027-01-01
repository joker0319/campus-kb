import { useEffect, useState } from 'react';
import Landing from './pages/Landing';
import Desk from './pages/Desk';
import Assistant from './pages/Assistant';
import Compose from './pages/ComposeWrapped';
import Archive from './pages/Archive';
import Skills from './pages/Skills';
import Login from './pages/Login';
import StyleProfile from './pages/StyleProfile';
import AdminAudit from './pages/AdminAudit';
import Sessions from './pages/Sessions';
import { loadSession, needsLogin, saveSession, type SessionUser } from './lib/auth';

type Route =
  | 'home'
  | 'desk'
  | 'assistant'
  | 'compose'
  | 'archive'
  | 'skills'
  | 'login'
  | 'style'
  | 'audit'
  | 'sessions';

const parse = (): Route => {
  if (window.location.hash.startsWith('#/desk')) return 'desk';
  if (window.location.hash.startsWith('#/assistant')) return 'assistant';
  if (window.location.hash.startsWith('#/compose')) return 'compose';
  if (window.location.hash.startsWith('#/archive')) return 'archive';
  if (window.location.hash.startsWith('#/skills')) return 'skills';
  if (window.location.hash.startsWith('#/login')) return 'login';
  if (window.location.hash.startsWith('#/style')) return 'style';
  if (window.location.hash.startsWith('#/audit')) return 'audit';
  if (window.location.hash.startsWith('#/sessions')) return 'sessions';
  return 'home';
};

function useHashRoute(): Route {
  const [route, setRoute] = useState(parse);
  useEffect(() => {
    const onHash = () => setRoute(parse());
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  return route;
}

export default function App() {
  const route = useHashRoute();
  const [session, setSession] = useState<SessionUser | null>(loadSession);

  // 切页时回到顶部：首页较长，直接进校稿台不应停在页中
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [route]);

  // 需要登录的页面：未登录时记住来路并跳到登录页
  const from = window.location.hash;
  useEffect(() => {
    if (needsLogin(from, session)) {
      window.location.hash = `#/login?from=${encodeURIComponent(from)}`;
    }
  }, [from, session]);

  if (route === 'login' || needsLogin(window.location.hash, session)) {
    const query = window.location.hash.split('?')[1] ?? '';
    const fromParam = new URLSearchParams(query).get('from') ?? '';
    return (
      <Login
        from={fromParam}
        onLogin={(user) => {
          saveSession(user);
          setSession(user);
        }}
      />
    );
  }
  if (route === 'desk') return <Desk />;
  if (route === 'assistant') return <Assistant />;
  if (route === 'compose') return <Compose />;
  if (route === 'archive') return <Archive />;
  if (route === 'skills') return <Skills />;
  if (route === 'style') return <StyleProfile />;
  if (route === 'audit') return <AdminAudit />;
  if (route === 'sessions') return <Sessions />;
  return <Landing />;
}
