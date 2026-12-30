import adapter from '@sveltejs/adapter-static';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, statSync } from 'node:fs';

const packageMetadata = JSON.parse(
  readFileSync(new URL('./package.json', import.meta.url), 'utf8')
);
const versionHash = createHash('sha256');

function hashVersionInput(relativePath) {
  const input = new URL(relativePath, import.meta.url);
  if (statSync(input).isDirectory()) {
    for (const entry of readdirSync(input).sort()) {
      hashVersionInput(`${relativePath}/${entry}`);
    }
    return;
  }

  versionHash.update(relativePath);
  versionHash.update('\0');
  versionHash.update(readFileSync(input));
}

for (const input of [
  './svelte.config.js',
  './tsconfig.json',
  './vite.config.ts',
  './src',
  './static'
]) {
  hashVersionInput(input);
}

// Every file of the build carries this version in its name. So it counts the
// packages that end up in the build or make it, and leaves out the tools that
// only check it: a new linter must not rename the whole web app.
const lockedPackages = JSON.parse(
  readFileSync(new URL('./package-lock.json', import.meta.url), 'utf8')
).packages;
for (const name of [
  ...Object.keys(packageMetadata.dependencies),
  '@sveltejs/adapter-static',
  '@sveltejs/kit',
  '@sveltejs/vite-plugin-svelte',
  '@tailwindcss/vite',
  'esbuild',
  'rollup',
  'svelte',
  'tailwindcss',
  'typescript',
  'vite'
].sort()) {
  versionHash.update(
    `${name}@${lockedPackages[`node_modules/${name}`].version}\0`
  );
}
versionHash.update(packageMetadata.version);

const sourceVersion = versionHash.digest('hex').slice(0, 12);

/** @type {import('@sveltejs/kit').Config} */
const config = {
  preprocess: vitePreprocess(),
  compilerOptions: {
    // Svelte 5.62 calls these old-fashioned. They work, and changing `use:`
    // to an attachment by script would run it again on every change of what it
    // reads, which takes the focus away from a field in an open dialog.
    warningFilter: ({ code }) =>
      ![
        'action_deprecated',
        'class_directive_deprecated',
        'const_tag_deprecated'
      ].includes(code)
  },
  kit: {
    version: {
      name: `${packageMetadata.version}-${sourceVersion}`
    },
    adapter: adapter({
      pages: '../pandrator/web/static',
      assets: '../pandrator/web/static',
      fallback: 'index.html',
      precompress: false,
      strict: true
    })
  }
};

export default config;
