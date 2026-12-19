import { expect, it } from "vitest";
import { handoffPrompt } from "./annotationHandoff";

const rectangle = {shape_type:"rectangle", points:[[1.8,2.4],[16.1,20.9]]};
const annotation = {imageWidth:30, imageHeight:25, shapes:[rectangle], flags:{annotation_sam_box:true}};
const task = {taskId:"annotation-test",name:"sample.png",image:new Blob(),annotation};

it("only prompts on a single requested valid rectangle and rounds outwards",()=>{
  expect(handoffPrompt(task)).toEqual([1,2,17,21]);
  for(const change of [
    {flags:{}}, {flags:{annotation_sam_box:"true"}}, {shapes:[rectangle,rectangle]},
    {shapes:[{...rectangle,shape_type:"polygon"}]}, {imageWidth:15},
    {shapes:[{...rectangle,points:[[2,2],[2,4]]}]},
    {shapes:[{...rectangle,points:[[0,0],[Number.NaN,4]]}]},
  ]) expect(handoffPrompt({...task,annotation:{...annotation,...change}})).toBeNull();
});
