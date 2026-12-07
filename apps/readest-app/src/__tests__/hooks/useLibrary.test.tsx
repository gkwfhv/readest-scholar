import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, test, vi } from 'vitest';
import { useLibrary } from '@/hooks/useLibrary';
import { useLibraryStore } from '@/store/libraryStore';

vi.mock('@/context/EnvContext', () => ({
  useEnv: () => ({ envConfig: {} }),
}));

describe('useLibrary', () => {
  afterEach(() => {
    cleanup();
    useLibraryStore.setState(useLibraryStore.getInitialState());
  });

  test('does not rerender its caller when an already loaded book advances a page', () => {
    useLibraryStore.getState().setLibrary([
      {
        hash: 'test-book',
        format: 'EPUB',
        title: 'Test Book',
        author: '',
        createdAt: 1000,
        updatedAt: 1000,
      },
    ]);
    const render = vi.fn(() => useLibrary());
    const { result } = renderHook(render);
    expect(result.current.libraryLoaded).toBe(true);
    const initialRenders = render.mock.calls.length;

    act(() => {
      useLibraryStore.getState().updateBookProgress('test-book', [2, 10], undefined);
    });

    expect(useLibraryStore.getState().getBookByHash('test-book')?.progress).toEqual([2, 10]);
    expect(render).toHaveBeenCalledTimes(initialRenders);
  });
});
