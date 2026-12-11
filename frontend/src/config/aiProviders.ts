export type ProviderCategory = 'core' | 'priority' | 'additional';

export interface AIProviderSpec {
  id: string;
  name: string;
  vendor: string;
  category: ProviderCategory;
  badge: string;
  supportsVisualAnchor: boolean;
  requiresProxy?: boolean;
  defaultBaseUrl: string;
  defaultModelId: string;
  modelOptions?: { id: string; label: string }[];
  apiKeyPlaceholder: string;
  requiresApiKey: boolean;
  portalUrl: string;
  portalLabel: string;
}

export interface UserProviderConfig {
  baseUrl: string;
  apiKey: string;
  modelId: string;
  customModelId?: string;
}

export interface FreePortalItem {
  id: string;
  name: string;
  url: string;
  note?: string;
}

// Strict image-provider scope: only Google Flow and Muse Image are
// selectable for image generation. ``mock`` remains available
// internally for testing but is not presented as a render provider.
export const AI_RENDER_PROVIDERS: AIProviderSpec[] = [
  {
    id: 'google-flow',
    name: 'Google Flow',
    vendor: 'Google Labs',
    category: 'core',
    badge: 'PRIMARY • Free Account Pool',
    supportsVisualAnchor: true,
    requiresProxy: true,
    defaultBaseUrl: 'https://labs.google/fx/api',
    defaultModelId: 'flow-imagen-anchor-pro',
    apiKeyPlaceholder: 'Otomatis via Sesi Akun PRO / SOCKS5',
    requiresApiKey: false,
    portalUrl: 'https://labs.google/fx/tools/flow',
    portalLabel: 'Google Flow',
  },
  {
    id: 'muse_image',
    name: 'Muse Image',
    vendor: 'Meta Model API (dev.meta.ai)',
    category: 'core',
    badge: 'Generate + Edit',
    supportsVisualAnchor: true,
    defaultBaseUrl: 'https://api.meta.ai/v1',
    defaultModelId: 'muse-image-1.0',
    modelOptions: [
      { id: 'muse-image-1.0', label: 'muse-image-1.0 (Generate & Edit)' },
    ],
    apiKeyPlaceholder: 'MODEL_API_KEY (dev.meta.ai dashboard)',
    requiresApiKey: true,
    portalUrl: 'https://dev.meta.ai/',
    portalLabel: 'Meta Model API',
  },
];

export const DEFAULT_FREE_PORTALS: FreePortalItem[] = [
  {
    id: 'free-ai-studio',
    name: 'Google AI Studio / Whisk',
    url: 'https://labs.google/fx/tools/whisk',
    note: 'Gratis kuota harian Google',
  },
  {
    id: 'free-leonardo',
    name: 'Leonardo.ai Free Tokens',
    url: 'https://app.leonardo.ai/',
    note: '150 token gratis per hari',
  },
  {
    id: 'free-ideogram',
    name: 'Ideogram Free Tier',
    url: 'https://ideogram.ai/',
    note: 'Kredit mingguan gratis',
  },
];
