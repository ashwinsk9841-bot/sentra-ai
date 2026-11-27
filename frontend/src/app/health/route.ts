import { NextRequest } from 'next/server';

import { GET as proxyGet } from '../api/[...path]/route';

export const dynamic = 'force-dynamic';

export function GET(request: NextRequest) {
  return proxyGet(request, { params: { path: ['live'] } });
}
