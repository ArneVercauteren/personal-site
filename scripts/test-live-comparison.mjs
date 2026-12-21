import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { simulate, parseAmount, tradeCost } from "../lib/liveComparison.ts";

const near = (a,b,eps=1e-8) => assert.ok(Math.abs(a-b)<eps, a+" vs "+b);
const model = { impact_book_cap: 100, volume_impact_coef: 0 };
const entry = {linear:0, slices:[[0,1,1e6,0.02]]};
const rows = [{d:"a",equity:100,cash:60,income:10},{d:"b",equity:104,cash:60,income:0},
  {d:"c",equity:115,cash:60,income:1}];
const spy = [{d:"a",v:100},{d:"b",v:110},{d:"c",v:121}];
const data = {rows,spy:{b:1.02},through:"c"};
const plans = {a:{entry},b:{entry},c:{entry}};

test("custom USD amounts reject ambiguous separators, negative and nonfinite values",()=>{
  near(parseAmount("$123,456.78"),123456.78);
  for(const s of ["", "1,23","0","-1","1e5","1.123","Infinity"]) assert.ok(Number.isNaN(parseAmount(s)));
});
test("same capital, capacity and drift, fully invested SPY with income",()=>{
  for (const n of [50,100,200]) {
    const r=simulate(n,"a","c",spy,data,plans,model);
    near(r.strategy[0].v,n);
    near(r.benchmark[0].v,n);
    near(r.strategy[1].v,n+Math.min(n,100)*0.1);
    near(r.strategy[2].v,n+Math.min(n,100)*0.4);
    near(r.market,1.21*1.02*n);
  }
});
test("fresh entry excludes prior gains and starting distributions, charges once",()=>{
  const edited = {...plans,b:{entry:{...entry,linear:0.01}}};
  const r=simulate(50,"b","c",spy,data,edited,model);
  near(r.strategy[1].v,49.5*56/44);
  near(r.market,55);
  near(r.costs,0.5);
});
test("review weights execute after overnight movement and replace the old fee",()=>{
  const changed = {...data,rows:[rows[0],{d:"b",open:110,cost:2,after:58,equity:118,income:0,cash:58}]};
  const review = {linear:0.01,slices:[[1,0,1e6,0.02],[0,1,1e6,0.02]]};
  const r=simulate(200,"a","b",spy,changed,{...plans,a:{entry,rebalance:review}},model);
  near(r.costs,2.25);
  near(r.invested,112.5*1.2);
  near(r.cash,112.5-2.25);
  assert.equal(simulate(200,"a","b",spy,changed,plans,model),null);
});
test("missing sessions or cost schedules never silently shorten a comparison",()=>{
  for (const prices of [spy.slice(1),[spy[0],spy[2]]]) assert.equal(simulate(100,"a","c",prices,data,plans,model),null);
  assert.equal(simulate(100,"a","c",spy,data,{},model),null);
  assert.equal(simulate(100,"b","b",spy,data,plans,model),null);
});

const json = path => JSON.parse(readFileSync("public/data/"+path+".json","utf8"));
const history = json("gen0194-comparison"), sizing = json("gen0194-sizing");
const base = "snapshots/"+json("manifest").snapshot_id;
const cfg = json(base+"/index").strategies.find(s => s.id==="gen0194").cost_model;
const market = json(base+"/benchmarks/sp500").equity_curve;

test("both historical schedules reproduce calibrated fees within a cent",()=>{
  for (const [i,row] of history.rows.entries()) {
    if (!row.open || row.d > "2026-12-18") continue;
    const prev = history.rows[i-1];
    const fee = tradeCost(sizing[prev.d].rebalance,prev.equity-prev.cash,cfg.impact_book_cap,cfg);
    near(fee*row.open/prev.equity,row.cost,0.01);
  }
});
test("all ledger starts, including fill dates, support both sides of capacity",()=>{
  for(const row of history.rows.slice(0,-1)){
    for(const n of [10000,50000000]){
      const r=simulate(n,row.d,history.through,market,history,sizing,cfg);
      assert.ok(r,row.d);
      near(r.strategy[0].v,n);
      near(r.benchmark[0].v,n);
      near(r.initialBook,Math.min(n-r.entryCost,cfg.impact_book_cap));
      assert.ok(r.cash>=-0.0001 && r.costs>=r.entryCost);
    }
  }
});
