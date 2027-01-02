// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import starlightLinksValidator from 'starlight-links-validator';
import starlightLlmsTxt from 'starlight-llms-txt';
import starlightMdTxt from 'starlight-md-txt';
import starlightOpenAPI, { openAPISidebarGroups } from 'starlight-openapi';

// One build for every target (issue #156): the deploy step sets DOCS_SITE (and
// DOCS_BASE for subpath hosting like GitHub Pages); the build itself never
// changes. site must be absolute — starlight-llms-txt derives llms.txt URLs
// from it.
const site = process.env.DOCS_SITE || 'http://localhost:4321';
const base = process.env.DOCS_BASE || undefined;

export default defineConfig({
  site,
  base,
  build: { format: 'directory' },
  integrations: [
    starlight({
      title: 'Purser',
      description: 'Self-hosted personal finance software, built to work safely with your own AI agent.',
      favicon: '/favicon.svg',
      // Purser's green as the site accent, and the home page's layout (#1200).
      customCss: ['./src/styles/theme.css', './src/styles/landing.css'],
      // The home page's hero: the tagline, where Purser runs and the web app.
      components: { Hero: './src/components/Hero.astro' },
      social: [
        { icon: 'github', label: 'Source on GitHub', href: 'https://github.com/mlamoure/purser' },
        { icon: 'discord', label: 'Purser on Discord', href: 'https://discord.gg/4YnFWRaSvq' },
      ],
      plugins: [
        starlightOpenAPI([
          {
            base: 'reference/rest-api',
            // Synced from ../frontend/openapi.json by scripts/sync-openapi.mjs
            // (npm pre{dev,build} hook) so the same checked-in artifact feeds
            // the rendered reference AND ships at /openapi.json.
            schema: './public/openapi.json',
            sidebar: { label: 'REST API', collapsed: true },
          },
        ]),
        starlightLlmsTxt({
          projectName: 'Purser',
          description:
            'Self-hosted personal finance software, built to work safely with your own AI agent. Use the web app, Purser for Linux or Purser for Mac, and connect your own agent over MCP or REST with permissions you choose.',
        }),
        starlightMdTxt({ format: '.md.txt' }),
        starlightLinksValidator({ errorOnRelativeLinks: false }),
      ],
      sidebar: [
        {
          label: 'Get started',
          items: [
            'tutorials/quickstart', 'tutorials/ai-setup', 'how-to/clients', 'how-to/connect-an-agent',
            'how-to/connect-openclaw', 'how-to/connect-muse',
          ],
        },
        {
          label: 'Accounts and imports',
          items: [
            'how-to/bank-sync-providers', 'how-to/simplefin', 'how-to/move-from-quicken-mac',
            'how-to/import-qif-csv', 'how-to/starting-balance',
          ],
        },
        {
          label: 'Everyday finances',
          items: [
            'how-to/search-transactions', 'how-to/review-new-transactions', 'how-to/split-transactions',
            'how-to/transfers', 'how-to/rules', 'how-to/suggestions', 'how-to/reconcile-an-account',
            'how-to/schedules-and-bills', 'how-to/review-spending', 'how-to/budgets',
          ],
        },
        {
          label: 'Investments, assets and loans',
          collapsed: true,
          items: [
            'how-to/manual-holdings', 'how-to/brokerage-trades', 'how-to/lots-and-awards',
            'how-to/crypto', 'how-to/hand-valued-assets', 'how-to/track-a-loan',
          ],
        },
        {
          label: 'Work with your agent',
          items: [
            'how-to/agent-ui', 'how-to/decide-from-a-chat',
            'how-to/ask-before-writes', 'how-to/watch-for-events', 'how-to/openclaw-webhooks',
          ],
        },
        {
          label: 'AI skills',
          collapsed: true,
          items: [
            { label: 'Overview', slug: 'how-to/agent-skills' },
            'skills/orders-and-receipts',
            'skills/budgets',
            'skills/weekly-review',
            'skills/bills-and-card-statements',
            'skills/splits-and-paychecks',
            'skills/brokerage-holdings',
            'skills/hand-valued-assets',
            'skills/watch-for-events',
            'skills/purser-ui',
            'how-to/amazon-orders',
          ],
        },
        {
          label: 'Run your server',
          collapsed: true,
          items: [
            'how-to/docker-compose', 'how-to/macos-uvx', 'how-to/kubernetes-helm',
            'how-to/reverse-proxy', 'how-to/tailscale', 'how-to/oidc', 'how-to/forgot-password',
            'how-to/disable-a-user',
            'how-to/upgrade', 'how-to/backup-restore', 'how-to/local-model', 'how-to/grafana',
          ],
        },
        {
          label: 'Reference',
          items: [
            'reference/mcp-tools',
            'reference/agent-tools',
            'reference/configuration',
            'reference/cli',
            'reference/events-webhooks',
            'reference/live',
            'reference/changelog',
            ...openAPISidebarGroups,
          ],
        },
        { label: 'How Purser works', items: [{ autogenerate: { directory: 'explanation' } }] },
      ],
    }),
  ],
});
