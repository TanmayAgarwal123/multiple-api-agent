import Anthropic from '@anthropic-ai/sdk';
import { getStore } from '@netlify/blobs';
import { handle } from '../live/core.mjs';

const NAMES = ['DEEPGRAM_API_KEY', 'AWS_BEARER_TOKEN_BEDROCK', 'BEDROCK_REGION', 'ANTHROPIC_CALL_MODEL', 'NREL_API_KEY', 'LIVE_CALLS_PER_DAY'];

export default async (req, context) => {
  const env = Object.fromEntries(NAMES.map((n) => [n, Netlify.env.get(n)?.trim() || undefined]));
  const region = /^[a-z]{2}(-[a-z]+)+-\d$/.test(env.BEDROCK_REGION || '') ? env.BEDROCK_REGION : 'us-east-1';
  return handle(req, {
    env, fetch, now: Date.now, log: (m) => console.error('live:', m), later: (p) => context.waitUntil(p),
    store: getStore({ name: 'live-calls', consistency: 'strong' }),
    // Every setting is explicit: Netlify can put its own ANTHROPIC_* values in the environment.
    claude: new Anthropic({ apiKey: null, authToken: env.AWS_BEARER_TOKEN_BEDROCK || 'none', baseURL: `https://bedrock-mantle.${region}.api.aws/anthropic`, timeout: 20_000, maxRetries: 1 }),
  }, { ip: context.ip, tz: context.geo?.timezone });
};

export const config = { path: '/api/live', rateLimit: { windowLimit: 40, windowSize: 60, aggregateBy: ['ip', 'domain'] } };
