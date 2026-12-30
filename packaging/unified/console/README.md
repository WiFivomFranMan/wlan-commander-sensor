# The web page people see after signing in
A React program for the API under `/api/v2/commander`. The sensor serves the finished build in `../portal/console`; it has no Node.js.

```
npm ci --ignore-scripts
npm run build
npm run dev
```
`build` checks the types and writes `../portal/console` with a list of hashes. `dev` is for trying things on your computer; it expects an API
on port 8444.

Commit the sources, `package-lock.json` and `../portal/console` together: the installer refuses a build that does not belong to its sources.
Tests without a browser: `node --experimental-strip-types --test tests/*.test.mjs`.
