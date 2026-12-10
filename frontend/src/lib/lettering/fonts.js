const FONT_LOADERS = {
	'comic-neue-v1': () => import('./fonts/comic-neue-v1.json', { with: { type: 'json' } }).then((module) => module.default),
	'noto-devanagari-v1': () => import('./fonts/noto-devanagari-v1.json', { with: { type: 'json' } }).then((module) => module.default)
};

export function createFontStore(loaders = FONT_LOADERS) {
	const loaded = new Map();
	const pending = new Map();
	return {
		has(fontId) {
			return Object.hasOwn(loaders, fontId);
		},
		get(fontId) {
			return loaded.get(fontId);
		},
		load(fontId) {
			if (loaded.has(fontId)) return Promise.resolve(loaded.get(fontId));
			if (pending.has(fontId)) return pending.get(fontId);
			const loader = Object.hasOwn(loaders, fontId) ? loaders[fontId] : null;
			if (!loader) return Promise.resolve(undefined);
			const request = new Promise((resolve) => resolve(loader())).then(
				(font) => {
					if (font) loaded.set(fontId, font);
					pending.delete(fontId);
					return font;
				},
				(error) => {
					pending.delete(fontId);
					throw error;
				}
			);
			pending.set(fontId, request);
			return request;
		}
	};
}

export const defaultFontStore = createFontStore();
export const neededFonts = (layout) => {
	const ids = new Set();
	for (const bubble of layout?.bubbles || []) {
		for (const line of bubble.lines || []) {
			if (line.font_id) ids.add(line.font_id);
		}
	}
	return [...ids];
};
export const needsComic = (layout) => neededFonts(layout).includes('comic-neue-v1');
export const needsDevanagari = (layout) => neededFonts(layout).includes('noto-devanagari-v1');
export const loadComic = () => defaultFontStore.load('comic-neue-v1');
export const loadDevanagari = () => defaultFontStore.load('noto-devanagari-v1');
