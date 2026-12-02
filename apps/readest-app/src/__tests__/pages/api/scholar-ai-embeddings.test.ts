import type { NextApiRequest, NextApiResponse } from 'next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import handler from '@/pages/api/scholar/ai/embeddings';

const state = vi.hoisted(() => ({ authenticated: true }));
vi.mock('@/utils/access', () => ({
  validateUserAndToken: async () =>
    state.authenticated ? { user: { id: 'reader' }, token: 'scholar-session' } : {},
}));

const upstream = vi.fn<typeof fetch>();
const vector = (entry: number) => Array.from({ length: 1024 }, () => entry);

async function call(body: unknown) {
  const req = {
    method: 'POST',
    headers: { authorization: 'Bearer scholar-session' },
    body,
  } as NextApiRequest;
  const res = { setHeader: vi.fn(), status: vi.fn(), json: vi.fn() };
  res.status.mockReturnValue(res);
  await handler(req, res as unknown as NextApiResponse);
  return res;
}

describe('Scholar server embeddings', () => {
  beforeEach(() => {
    state.authenticated = true;
    upstream.mockReset();
    vi.stubEnv('SCHOLAR_EMBEDDING_BASE_URL', 'http://embedding:11434/v1');
    vi.stubGlobal('fetch', upstream);
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it('requires a Scholar session before contacting the model container', async () => {
    state.authenticated = false;
    expect((await call({ texts: ['test'] })).status).toHaveBeenCalledWith(401);
    expect(upstream).not.toHaveBeenCalled();
  });

  it('sends only the document texts and server model to the container and restores input order', async () => {
    upstream.mockResolvedValue(
      Response.json({
        data: [
          { index: 1, embedding: vector(2) },
          { index: 0, embedding: vector(1) },
        ],
      }),
    );
    const res = await call({ texts: ['first', 'second'], model: 'ignored', apiKey: 'ignored' });
    expect(upstream).toHaveBeenCalledWith(
      'http://embedding:11434/v1/embeddings',
      expect.objectContaining({
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          model: 'openai/text-embedding-3-small',
          input: ['first', 'second'],
          encoding_format: 'float',
        }),
      }),
    );
    expect(res.status).toHaveBeenCalledWith(200);
    expect(res.json).toHaveBeenCalledWith({ embeddings: [vector(1), vector(2)] });
  });

  it('rejects malformed or oversized input and invalid vectors', async () => {
    expect((await call({ texts: new Array(17).fill('text') })).status).toHaveBeenCalledWith(400);
    expect(upstream).not.toHaveBeenCalled();
    upstream.mockResolvedValue(Response.json({ data: [{ index: 0, embedding: [1] }] }));
    expect((await call({ texts: ['test'] })).status).toHaveBeenCalledWith(502);
  });
});
