from pathlib import Path
import pytest
from gcode_overhangs import run_check
from overhang_fixtures import fill


def supported(path: Path, *, gap='0.2', enabled='1', support_z=.4, support_owner='ITEM', shift=0, omit=False, height=.2, target_z=.8, explicit=True):
    lines=['G90','M83','EXCLUDE_OBJECT_DEFINE NAME=ITEM','EXCLUDE_OBJECT_DEFINE NAME=OTHER']
    zs=sorted(set([.2,.4,.6,target_z]+([] if omit else [support_z])))
    for z in zs:
        lines += [';LAYER_CHANGE',f';Z:{z}',f'G1 Z{z}']
        if explicit: lines += [f';HEIGHT:{height}']
        if z==support_z and not omit:
            lines += [f'EXCLUDE_OBJECT_START NAME={support_owner}',';TYPE:Support interface',';WIDTH:0.45']
            lines += fill((10+shift,10,50+shift,50))
            lines += [f'EXCLUDE_OBJECT_END NAME={support_owner}']
        lines += ['EXCLUDE_OBJECT_START NAME=ITEM',';TYPE:Internal solid infill',';WIDTH:0.45']
        lines += fill((10,10,50,50) if z==target_z else (10,10,12,12))
        lines += ['EXCLUDE_OBJECT_END NAME=ITEM']
    lines += ['; initial_layer_print_height = 0.2',f'; layer_height = {height if explicit else "unknown"}', f'; enable_support = {enabled}',f'; support_top_z_distance = {gap}']
    path.write_text('\n'.join(lines)+'\n')
    return path


def verdict(path):
    return next(o for o in run_check(str(path),png=None,bridge_max=5)['objects'] if o['name']=='ITEM')


def test_support_with_declared_removable_gap_is_not_air(tmp_path):
    r=verdict(supported(tmp_path/'p.gcode'))
    assert r['status'] != 'FAIL', r
    assert r['unsupported_mm2'] == 0


@pytest.mark.parametrize('change',[{'omit':True},{'shift':60},{'support_owner':'OTHER'},{'support_z':.2},{'gap':'0'},{'gap':'bad'},{'gap':'NaN'},{'gap':'inf'},{'gap':'-0.2'},{'enabled':'0'},{'enabled':'unknown'},{'explicit':False},{'gap':'5'}])
def test_unverified_or_wrong_support_remains_fail(tmp_path,change):
    assert verdict(supported(tmp_path/'p.gcode',**change))['status']=='FAIL'


def test_fixed_point28_gap_is_rounded_once(tmp_path):
    p=supported(tmp_path/'p.gcode',height=.28,target_z=1.04,support_z=.48)
    assert verdict(p)['unsupported_mm2']==0


def test_old_support_not_persistent_after_allowed_gap(tmp_path):
    p=supported(tmp_path/'p.gcode',height=.2,target_z=1.4,support_z=.4)
    assert verdict(p)['status']=='FAIL'
