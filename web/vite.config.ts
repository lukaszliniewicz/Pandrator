import { sveltekit } from '@sveltejs/kit/vite';
import tailwindcss from '@tailwindcss/vite';
import { readFileSync, readdirSync } from 'node:fs';
import { defineConfig, type Plugin } from 'vite';

/**
 * What pdf.js fetches by name while it draws: the decoders of the two image
 * formats scanners use, and the character maps of Chinese, Japanese and Korean
 * documents. The page asks for them under `pdfjs/<version>/`.
 */
function pdfjsFiles(): Plugin {
  const root = new URL('./node_modules/pdfjs-dist/', import.meta.url);
  const { version } = JSON.parse(
    readFileSync(new URL('package.json', root), 'utf8')
  );
  const files = [
    'wasm/openjpeg.wasm',
    'wasm/LICENSE_OPENJPEG',
    'wasm/LICENSE_PDFJS_OPENJPEG',
    'wasm/jbig2.wasm',
    'wasm/LICENSE_JBIG2',
    'wasm/LICENSE_PDFJS_JBIG2',
    ...readdirSync(new URL('cmaps/', root)).map((name) => `cmaps/${name}`)
  ];
  let base = '/node_modules/pdfjs-dist/';
  let emit = false;
  return {
    name: 'pandrator-pdfjs-files',
    configResolved(config) {
      if (config.command === 'build')
        base = `/_app/immutable/pdfjs/${version}/`;
      emit = config.command === 'build';
    },
    resolveId: (id) =>
      id === 'virtual:pdfjs-files' ? '\0virtual:pdfjs-files' : undefined,
    load: (id) =>
      id === '\0virtual:pdfjs-files'
        ? `export default ${JSON.stringify(base)};`
        : undefined,
    generateBundle() {
      if (!emit || this.environment.name !== 'client') return;
      for (const name of files)
        this.emitFile({
          type: 'asset',
          fileName: `${base.slice(1)}${name}`,
          source: readFileSync(new URL(name, root))
        });
    }
  };
}

export default defineConfig({
  plugins: [tailwindcss(), sveltekit(), pdfjsFiles()],
  build: {
    rollupOptions: {
      output: {
        // One file for all icons: they are a few hundred bytes each, and nearly
        // half of the scripts of a page were single ones. Vite 8 (Rolldown)
        // calls this `advancedChunks`.
        manualChunks: (id) =>
          id.includes('/node_modules/@lucide/svelte/') ? 'icons' : undefined
      }
    }
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8097'
    }
  }
});
