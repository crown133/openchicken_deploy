"""Tiny tracking contract probes, not trained policies; requires onnx and numpy."""
from pathlib import Path
import copy
import numpy as np
import onnx
from onnx import TensorProto as T, helper as h, numpy_helper as nh

ROOT = Path(__file__).parent


def info(name, shape, dtype=T.FLOAT):
    return h.make_tensor_value_info(name, dtype, shape)


# Expose ten chronological gyro samples, current previous-action/q/qd, and a
# four-frame embedded phase. A wrong history order or counter is directly visible.
model = h.make_model(h.make_graph([
    h.make_node('Gather', ['history', 'gyro_index'], ['gyro_history'], axis=2),
    h.make_node('Gather', ['history', 'last_frame'], ['current'], axis=1),
    h.make_node('Gather', ['current', 'probe_indices'], ['probes'], axis=1),
    h.make_node('Mod', ['time_step', 'length'], ['phase'], fmod=0),
    h.make_node('Cast', ['phase'], ['phase_float'], to=T.FLOAT),
    h.make_node('Concat', ['gyro_history', 'probes', 'phase_float'], ['action'], axis=1),
], 'tracking', [info('time_step', ['batch', 1], T.INT64), info('history', ['batch', 10, 48])],
    [info('action', ['batch', 14])], [
        nh.from_array(np.array(0, np.int64), 'gyro_index'),
        nh.from_array(np.array(9, np.int64), 'last_frame'),
        nh.from_array(np.array([34, 6, 20], np.int64), 'probe_indices'),
        nh.from_array(np.array(4, np.int64), 'length'),
    ]), opset_imports=[h.make_opsetid('', 17)], ir_version=8)
onnx.checker.check_model(model)
onnx.save(model, ROOT / 'tracking.onnx')


def variant(name, mutate):
    changed = copy.deepcopy(model)
    mutate(changed)
    onnx.save(changed, ROOT / (name + '.onnx'))


variant('tracking_bad_history', lambda m: setattr(m.graph.input[1].type.tensor_type.shape.dim[2], 'dim_value', 47))
variant('tracking_bad_time_type', lambda m: setattr(m.graph.input[0].type.tensor_type, 'elem_type', T.FLOAT))
variant('tracking_bad_time_shape', lambda m: setattr(m.graph.input[0].type.tensor_type.shape.dim[1], 'dim_value', 2))
variant('tracking_missing_time', lambda m: setattr(m.graph.input[0], 'name', 'motion_latent'))
variant('tracking_extra_input', lambda m: m.graph.input.append(info('extra', [1])))
