import {defineConfig} from 'vite';
import {fileURLToPath} from 'node:url';

// First-party MCP frontends live outside the `frontend/` root, so Node module
// resolution cannot walk up to `frontend/node_modules` from their own path.
// Alias the shared runtime dependencies explicitly; this keeps one copy of React
// in the bundle and works from a clean checkout after `npm ci`.
const dependency = name => fileURLToPath(new URL('./node_modules/' + name, import.meta.url));

export default defineConfig({
  base:'/chat/',
  resolve:{alias:{
    react:dependency('react'),
    'react-dom':dependency('react-dom'),
    'react-markdown':dependency('react-markdown'),
    'remark-gfm':dependency('remark-gfm'),
    'lucide-react':dependency('lucide-react'),
  }},
  build:{outDir:'../src/agent_base/static/chat',emptyOutDir:true},
  server:{proxy:{'/api':'http://127.0.0.1:8765'}},
});
