import js from '@eslint/js';
import svelte from 'eslint-plugin-svelte';
import globals from 'globals';
import tseslint from 'typescript-eslint';

export default tseslint.config(
  {
    ignores: [
      '.svelte-kit/**',
      'build/**',
      'graphify-out/**',
      'node_modules/**',
      'playwright-report/**',
      'src/lib/api.generated.ts',
      'pandrator_manager/recovery_ui/static/model-groups.js',
      'test-results/**'
    ]
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  ...svelte.configs['flat/recommended'],
  {
    files: ['**/*.{ts,svelte}'],
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.es2024
      },
      parserOptions: {
        parser: tseslint.parser
      }
    },
    rules: {
      '@typescript-eslint/consistent-type-imports': [
        'error',
        { fixStyle: 'inline-type-imports' }
      ],
      '@typescript-eslint/no-explicit-any': 'error',
      '@typescript-eslint/no-unused-vars': [
        'error',
        {
          argsIgnorePattern: '^_',
          caughtErrorsIgnorePattern: '^_',
          varsIgnorePattern: '^_'
        }
      ],
      'no-undef': 'off',
      'svelte/no-at-html-tags': 'error',
      'svelte/no-navigation-without-resolve': 'off',
      // The rule also reports short-lived local Set and URLSearchParams values,
      // which never participate in Svelte reactivity. Reactive collections are
      // reviewed explicitly instead of forcing Svelte wrappers everywhere.
      'svelte/prefer-svelte-reactivity': 'off',
      'svelte/require-each-key': 'off'
    }
  },
  {
    // Both are missing when Pandrator is opened over plain HTTP from another
    // computer.
    files: ['src/**/*.{ts,svelte}'],
    ignores: ['src/lib/api.ts', 'src/lib/sha256.ts'],
    rules: {
      'no-restricted-syntax': [
        'error',
        {
          selector: "MemberExpression[property.name='randomUUID']",
          message: "Use createId() from '$lib/api'."
        },
        {
          selector: "MemberExpression[property.name='subtle']",
          message: "Use sha256Hex() from '$lib/sha256'."
        }
      ]
    }
  },
  {
    files: ['*.ts', 'tests/**/*.ts'],
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.node
      }
    }
  },
  {
    files: ['**/*.{js,mjs}'],
    ...tseslint.configs.disableTypeChecked,
    languageOptions: {
      globals: globals.node
    }
  },
  {
    files: ['**/*.mjs'],
    rules: {
      // ES module imports may shadow Node globals; duplicate local names still fail.
      'no-redeclare': ['error', { builtinGlobals: false }]
    }
  },
  {
    files: ['pandrator_manager/recovery_ui/static/*.js'],
    languageOptions: {
      ecmaVersion: 'latest',
      sourceType: 'module',
      globals: {
        ...globals.browser,
        ...globals.es2024
      }
    },
    rules: {
      'no-unused-vars': [
        'error',
        {
          argsIgnorePattern: '^_',
          caughtErrorsIgnorePattern: '^_',
          varsIgnorePattern: '^_'
        }
      ]
    }
  }

);
