import numpy as np
from wrappers.stim_wrapper import (convert_i_to_meas_type)
import collections
from wrappers.stim_wrapper import simulate_stim_polar_code_normal
from wrappers.polar_wrapper import get_logical_error_on_accepted_states_SCL
from Decoders.SCL import PyDecoderPolarSCL 

n = 5

shots = int(1e7)

set_type = "test"

seed = 0

if set_type == "train":
    seed = 123456 # for training
else:
    # seed = 999999 # for testing
    seed = 999999 + 30000
# seed = 999999 + 30000
# seed = 999999 + 40000
# seed = 999999 + 50000
decoder_type = "anqi"
accept_all = True #a

# i_list = [7]
i_list = [8]
# i_list = [4]
# lstate_list = ["x", "z"]
# sim_type_list = ["m1", "normal"]
p_error_list = [0.01, 0.02, 0.025, 0.03, 0.035, 0.04, 0.045, 0.05]
lstate_list = ["x"]
sim_type_list = ["normal"]
# p_error_list = [0.01]



for i in i_list:
    zpos_list = [-1, -1, 1, 3, 6, 7, 22, 15, 90, 31, 362]
    zpos_list[n] = i-1
    for lstate in lstate_list:
        for sim_type in sim_type_list:
            for p_error in p_error_list:
                # i = 6
                # lstate = "x"
                # sim_type = "m1"
                # p_error = 0.005


                results = simulate_stim_polar_code_normal(n, lstate, sim_type, i, p_error, shots, seed)

                # updating the counter with the new results
                current_counter = collections.Counter()
                current_counter.update(results)

                # this is for decoding the result
                meas_type = convert_i_to_meas_type(i, n, lstate)

                counts = dict(current_counter)
                total_shots = sum(counts.values())

                zpos_list = [-1, -1, 1, 3, 6, 7, 22, 15, 90, 31, 362]
                zpos_list[n] = i - 1

                frozen_bits_mask = np.ones(2**n, dtype=np.int32)
                frozen_bits_mask[i-1] = 0
                frozen_bits_mask = list(frozen_bits_mask)

                if sim_type == "m1":
                    circuit_type = "proposal"
                else:
                    circuit_type = "baseline"

                save_dataset_path = f"dataset_GNN/{set_type}/polar_{circuit_type}_n{n}_i{i}_{lstate}_p{p_error}_{seed}.npz"

                decoder = PyDecoderPolarSCL(1, 2**n, 1, frozen_bits_mask)
                count_accept, count_logerror, count_undecided, ler, detect_normal, decoding_normal, count_tp, count_fp, count_fn, count_tn = \
                        get_logical_error_on_accepted_states_SCL(
                            n, lstate.upper(), counts, decoder, p_error,zpos_list, True, save_dataset_path, sim_type
                        )
                print(count_accept, count_logerror, count_undecided, 1-ler, detect_normal, decoding_normal) 
                print(count_tp, count_fp, count_fn, count_tn, (count_tp + count_fn) / shots, (count_fp + count_tn) / (count_tp + count_fn), (count_fp + count_tn) / count_tp)
