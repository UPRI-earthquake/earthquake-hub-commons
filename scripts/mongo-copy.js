const { readdirSync } = require('node:fs');
const { spawnSync } = require('node:child_process');
const { db } = require('./src/db/knex');
const { connectOrThrow } = require('./scripts/find-duplicates');
const mongoose = require('mongoose');

const copySteps = [
  'people-and-sensors',
  'earthquakes',
  'community',
  'significant-eq-details',
];

const collections = [
  ['accounts', 'accounts'],
  ['devices', 'devices'],
  ['events', 'events'],
  ['comments', 'comments'],
  ['contributionevents', 'contribution_events'],
  ['significant-eqs', 'significant_eq_details'],
];

async function verifySchema() {
  const expected = readdirSync('./src/db/migrations').filter(name => name.endsWith('.js')).sort();
  const applied = (await db('knex_migrations').pluck('name')).sort();
  if (expected.join('\n') !== applied.join('\n')) {
    throw new Error('Destination schema does not match the pinned copy tools. Check the schema and backend image.');
  }
}

async function counts(source) {
  const records = [];
  for (const [collection, table] of collections) {
    const from = await source.collection(collection).countDocuments({});
    const [{ count }] = await db(table).count('* as count');
    records.push({ source: collection, documents: from, target: table, rows: count });
  }
  return records;
}

function copy(step, dryRun = false) {
  const args = ['run', 'db:pg:copy-' + step];
  if (dryRun) args.push('--', '--dry-run');
  const result = spawnSync('npm', args, { stdio: 'inherit' });
  if (result.status !== 0) {
    throw new Error(`${step} failed (${result.error?.message || result.signal || result.status}).`);
  }
}

async function main() {
  let completed = 'none';
  try {
    const mode = process.argv[2];
    if (mode !== 'plan' && mode !== 'apply') throw new Error('Expected plan or apply.');
    await verifySchema();
    const source = await connectOrThrow();
    console.log('Baseline counts');
    console.table(await counts(source));
    if (mode === 'plan') {
      copy(copySteps[0], true);
      console.log('Later copy steps need records created by earlier steps to check relationships.');
      return;
    }
    for (const step of copySteps) {
      copy(step);
      completed = step;
      console.log(`Completed: ${step}`);
    }
    console.log('Post-copy counts');
    console.table(await counts(source));
    console.log('Review skips and check representative records before restarting Commons.');
  } catch (err) {
    console.error(`${err.message} Last completed copy step: ${completed}.`);
    process.exitCode = 1;
  } finally {
    await Promise.all([mongoose.disconnect(), db.destroy()]);
  }
}

main().catch(err => {
  console.error(err.message);
  process.exitCode = 1;
});
