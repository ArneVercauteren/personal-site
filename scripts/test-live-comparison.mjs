import { test } from "node:test";
import assert from "node:assert/strict";
import { compare } from "../lib/liveComparison.ts";

const points = [{d:"a",v:100},{d:"b",v:104}];
const spy = [{d:"a",v:100},{d:"b",v:110}];
const data = {rows:[{d:"a",equity:100,cash:60,income:15},
                    {d:"b",equity:104,cash:60,income:0}],spy:{}};
const run = mode => compare(points,spy,data,mode);
const near = (a,b) => assert.ok(Math.abs(a-b)<1e-8);

test("matching uses previous close and ignores starting distributions",()=>{
  near(run("matched").benchmark[1].v,104);
  near(run("matched").strategy[1].v,104);
  near(run("full").strategy[1].v,110);
  near(run("original").benchmark[1].v,110);
});
test("no silent gap filling, no division by zero",()=>{
  assert.equal(compare(points,spy.slice(1),data,"matched"),null);
  const cash = structuredClone(data);
  cash.rows[0].cash = 100;
  assert.equal(compare(points,spy,cash,"full"),null);
});
test("opening rebalance charges cost once and changes exposure intraday",()=>{
  const changed = structuredClone(data);
  Object.assign(changed.rows[1],{open:102,after:21,cost:1,cash:21});
  near(compare(points,spy,changed,"full").strategy[1].v,100*(42/40)*(82/80));
});
