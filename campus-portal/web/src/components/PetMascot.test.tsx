import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { PetMascot } from './PetMascot';

describe('墨点助手入口', () => {
  it('是进入资料库查询的链接', () => {
    render(<PetMascot />);
    const entry = screen.getByRole('link', { name: '进入资料库查询' });
    expect(entry.getAttribute('href')).toBe('#/assistant');
    expect(screen.getByText('资料库查询')).toBeTruthy();
  });

  it('不再出现校验台词或问题数字', () => {
    render(<PetMascot />);
    expect(screen.queryByText(/17 处/)).toBeNull();
    expect(screen.queryByText(/换一条校验提示/)).toBeNull();
  });
});
