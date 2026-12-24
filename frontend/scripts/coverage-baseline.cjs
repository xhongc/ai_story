// The legacy Vue frontend has no unit-test suite yet. Count every JS module and
// each Vue script block as uncovered; never turn an empty test run into a pass.
const fs = require('node:fs');
const path = require('node:path');
const { createInstrumenter } = require('istanbul-lib-instrument');
const { createCoverageMap } = require('istanbul-lib-coverage');
const libReport = require('istanbul-lib-report');
const reports = require('istanbul-reports');
const { parseComponent } = require('vue-template-compiler');

const root = path.resolve(__dirname, '..');
const coverage = createCoverageMap({});
let modules = 0;
let components = 0;
function scan(directory) {
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const filename = path.join(directory, entry.name);
    if (entry.isDirectory()) { scan(filename); continue; }
    if (!/\.(js|vue)$/.test(entry.name) || /\.(test|spec)\./.test(entry.name)) continue;
    const source = fs.readFileSync(filename, 'utf8');
    let script = source;
    if (entry.name.endsWith('.vue')) {
      components += 1;
      const block = parseComponent(source).script;
      script = block ? '\n'.repeat(source.slice(0, block.start).split('\n').length - 1) + block.content : '';
    } else modules += 1;
    const instrumenter = createInstrumenter({ esModules: true, parserPlugins: ['jsx'] });
    instrumenter.instrumentSync(script, filename);
    coverage.addFileCoverage(instrumenter.lastFileCoverage());
  }
}
scan(path.join(root, 'src'));
const directory = path.join(root, 'coverage');
const context = libReport.createContext({ dir: directory, coverageMap: coverage });
for (const format of ['text-summary', 'json', 'json-summary', 'html', 'lcovonly']) {
  reports.create(format).execute(context);
}
fs.writeFileSync(path.join(directory, 'baseline.json'), JSON.stringify({
  status: 'no-unit-tests', modules, components,
  scope: 'All src JavaScript and Vue script blocks; templates and styles excluded',
  note: 'Uncovered baseline only; no unit tests were executed.',
}, null, 2) + '\n');
console.log(`No unit tests configured: ${modules} JavaScript modules and ${components} Vue components counted as uncovered.`);
