import { StyleProfilePanel } from '../components/StyleProfilePanel';

/**
 * 独立页面：#/style —— 直接打开账号风格校准面板（与侧栏入口共用同一个组件），
 * 方便把链接发给编辑，也避免只能从侧栏进。
 */
export default function StyleProfile() {
  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'grid',
        placeItems: 'center',
        background: 'var(--paper, #f7f5f0)',
      }}
    >
      <StyleProfilePanel onClose={() => (window.location.hash = '#/compose')} />
    </div>
  );
}
