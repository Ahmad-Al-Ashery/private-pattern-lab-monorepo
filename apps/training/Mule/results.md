# with counterparties

UNDERSAMPLE_NOT_MULE=2000 ./run.sh
==> ETL every account (no account cap)
JSONL keeps every mule account and 2000 not_mule accounts (seed 7)
INFO profiling 89,592 accounts
INFO kept 12,005,816 payments touching profiled accounts
INFO checking 12,005,816 outbound payments against the transfer file
INFO transfer confirmation matched 12,005,816 outbound payments
INFO profiled 5,000 / 89,592 accounts
INFO profiled 10,000 / 89,592 accounts
INFO profiled 15,000 / 89,592 accounts
INFO profiled 20,000 / 89,592 accounts
INFO profiled 25,000 / 89,592 accounts
INFO profiled 30,000 / 89,592 accounts
INFO profiled 35,000 / 89,592 accounts
INFO profiled 40,000 / 89,592 accounts
INFO profiled 45,000 / 89,592 accounts
INFO profiled 50,000 / 89,592 accounts
INFO profiled 55,000 / 89,592 accounts
INFO profiled 60,000 / 89,592 accounts
INFO profiled 65,000 / 89,592 accounts
INFO profiled 70,000 / 89,592 accounts
INFO profiled 75,000 / 89,592 accounts
INFO profiled 80,000 / 89,592 accounts
INFO profiled 85,000 / 89,592 accounts
INFO profiled 89,592 / 89,592 accounts
INFO features /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/account_features.csv
INFO jsonl /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/accounts.jsonl counts {'not_mule': 2000, 'mule': 71}
==> GraphToken split and validate
{'train': 1657, 'validation': 207, 'test': 207}
data/train.jsonl: rows=1657 calls={'not_mule': 1600, 'mule': 57}
data/validation.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
data/test.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
==> train configs/train.json
Loading weights: 100%|█████████████████████████████████████████████████████████████████████████████████████████████████████████████████| 338/338 [00:01<00:00, 274.29it/s]
trainable params: 18,464,768 || all params: 1,562,179,072 || trainable%: 1.1820
epoch 1/5: 0%| | 0/829 [00:00<?, ?it/s]/home/hack/Desktop/raptorx/projects/mule-detection/GraphToken/graphtoken/training.py:236: UserWarning: Converting a tensor with requires_grad=True to a scalar may lead to unexpected behavior.
Consider using tensor.detach() first. (Triggered internally at /\_\_w/pytorch/pytorch/torch/csrc/autograd/generated/python_variable_methods.cpp:822.)
loss=f"{float(loss):.4f}",
epoch 1/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:32<00:00, 1.83it/s, cls=0.0005, gen=0.0384, loss=0.0389]
validation epoch=1: {'loss': 0.29313633943176964, 'accuracy': 0.966183574879227, 'balanced_accuracy': 0.5, 'macro_f1': 0.4914004914004914}  
epoch 2/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:26<00:00, 1.86it/s, cls=0.0432, gen=0.0510, loss=0.0942]
validation epoch=2: {'loss': 0.1624487285466435, 'accuracy': 0.9710144927536232, 'balanced_accuracy': 0.5714285714285714, 'macro_f1': 0.6176108374384237}  
epoch 3/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:35<00:00, 1.82it/s, cls=0.1406, gen=0.0053, loss=0.1459]
validation epoch=3: {'loss': 0.1359866765985946, 'accuracy': 0.9710144927536232, 'balanced_accuracy': 0.5714285714285714, 'macro_f1': 0.6176108374384237}  
epoch 4/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:31<00:00, 1.84it/s, cls=0.0002, gen=0.0179, loss=0.0181]
validation epoch=4: {'loss': 0.12318620050497814, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}  
epoch 5/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:29<00:00, 1.84it/s, cls=0.0006, gen=0.0014, loss=0.0020]
validation epoch=5: {'loss': 0.12330872078424503, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}  
==> test results
Loading weights: 100%|█████████████████████████████████████████████████████████████████████████████████████████████████████████████████| 338/338 [00:00<00:00, 520.05it/s]
{
"accuracy": 0.9758454106280193,
"balanced_accuracy": 0.6428571428571428,
"loss": 0.10919870323526154,
"macro_f1": 0.7160493827160493
}

# without counterparties

==> ETL every account (no account cap)
JSONL keeps every mule account and 2000 not_mule accounts (seed 7)
INFO profiling 89,592 accounts
INFO kept 12,005,816 payments touching profiled accounts
INFO profiled 5,000 / 89,592 accounts
INFO profiled 10,000 / 89,592 accounts
INFO profiled 15,000 / 89,592 accounts
INFO profiled 20,000 / 89,592 accounts
INFO profiled 25,000 / 89,592 accounts
INFO profiled 30,000 / 89,592 accounts
INFO profiled 35,000 / 89,592 accounts
INFO profiled 40,000 / 89,592 accounts
INFO profiled 45,000 / 89,592 accounts
INFO profiled 50,000 / 89,592 accounts
INFO profiled 55,000 / 89,592 accounts
INFO profiled 60,000 / 89,592 accounts
INFO profiled 65,000 / 89,592 accounts
INFO profiled 70,000 / 89,592 accounts
INFO profiled 75,000 / 89,592 accounts
INFO profiled 80,000 / 89,592 accounts
INFO profiled 85,000 / 89,592 accounts
INFO profiled 89,592 / 89,592 accounts
INFO features /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/account_features.csv
INFO jsonl /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/accounts.jsonl counts {'not_mule': 2000, 'mule': 71}
==> split ../ETL/data/accounts.jsonl
{'train': 1657, 'validation': 207, 'test': 207}
==> validate splits
data/train.jsonl: rows=1657 calls={'not_mule': 1600, 'mule': 57}
data/validation.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
data/test.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
==> train configs/train.json
Loading weights: 100%|████████████████████████████████████████████████████████| 338/338 [00:00<00:00, 519.63it/s]
trainable params: 18,464,768 || all params: 1,562,179,072 || trainable%: 1.1820
epoch 1/5: 0%| | 0/829 [00:00<?, ?it/s]/home/hack/Desktop/raptorx/projects/mule-detection/GraphToken/graphtoken/training.py:236: UserWarning: Converting a tensor with requires_grad=True to a scalar may lead to unexpected behavior.
Consider using tensor.detach() first. (Triggered internally at /\_\_w/pytorch/pytorch/torch/csrc/autograd/generated/python_variable_methods.cpp:822.)
loss=f"{float(loss):.4f}",
epoch 1/5: 100%|██████████████████████████| 829/829 [07:34<00:00, 1.82it/s, cls=0.0017, gen=0.0467, loss=0.0484]
validation epoch=1: {'loss': 0.3104045544655841, 'accuracy': 0.966183574879227, 'balanced_accuracy': 0.5, 'macro_f1': 0.4914004914004914}
epoch 2/5: 100%|██████████████████████████| 829/829 [07:35<00:00, 1.82it/s, cls=0.0051, gen=0.0107, loss=0.0158]
validation epoch=2: {'loss': 0.14784887623570214, 'accuracy': 0.9758454106280193, 'balanced_accuracy': 0.6428571428571428, 'macro_f1': 0.7160493827160493}
epoch 3/5: 100%|██████████████████████████| 829/829 [07:28<00:00, 1.85it/s, cls=0.1016, gen=0.0051, loss=0.1066]
validation epoch=3: {'loss': 0.1335194971283132, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}
epoch 4/5: 100%|██████████████████████████| 829/829 [07:31<00:00, 1.84it/s, cls=0.0001, gen=0.0044, loss=0.0044]
validation epoch=4: {'loss': 0.13883597596336236, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}
epoch 5/5: 100%|██████████████████████████| 829/829 [07:32<00:00, 1.83it/s, cls=0.0010, gen=0.0002, loss=0.0013]
validation epoch=5: {'loss': 0.1352721856594074, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}
Early stopping after 5 epochs
==> evaluate calls on data/test.jsonl
Loading weights: 100%|████████████████████████████████████████████████████████| 338/338 [00:00<00:00, 535.63it/s]
{  
 "accuracy": 0.9710144927536232,
"balanced_accuracy": 0.7092857142857143,
"loss": 0.11341607826677948,
"macro_f1": 0.7425373134328358
}

# one file input

==> ETL every account (no account cap)
JSONL keeps every mule account and 2000 not_mule accounts (seed 7)
INFO profiling 89,592 accounts
INFO kept 11,993,654 payments touching profiled accounts
INFO profiled 5,000 / 89,592 accounts
INFO profiled 10,000 / 89,592 accounts
INFO profiled 15,000 / 89,592 accounts
INFO profiled 20,000 / 89,592 accounts
INFO profiled 25,000 / 89,592 accounts
INFO profiled 30,000 / 89,592 accounts
INFO profiled 35,000 / 89,592 accounts
INFO profiled 40,000 / 89,592 accounts
INFO profiled 45,000 / 89,592 accounts
INFO profiled 50,000 / 89,592 accounts
INFO profiled 55,000 / 89,592 accounts
INFO profiled 60,000 / 89,592 accounts
INFO profiled 65,000 / 89,592 accounts
INFO profiled 70,000 / 89,592 accounts
INFO profiled 75,000 / 89,592 accounts
INFO profiled 80,000 / 89,592 accounts
INFO profiled 85,000 / 89,592 accounts
INFO profiled 89,592 / 89,592 accounts
INFO features /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/account_features.csv
INFO jsonl /home/hack/Desktop/raptorx/projects/mule-detection/ETL/data/accounts.jsonl counts {'not_mule': 2000, 'mule': 71}
==> split ../ETL/data/accounts.jsonl
{'train': 1657, 'validation': 207, 'test': 207}
==> validate splits
data/train.jsonl: rows=1657 calls={'not_mule': 1600, 'mule': 57}
data/validation.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
data/test.jsonl: rows=207 calls={'not_mule': 200, 'mule': 7}
==> train configs/train.json
Loading weights: 100%|█████████████████████████████████████████████████████████████████████████████████████████████████████████████████| 338/338 [00:00<00:00, 549.15it/s]
trainable params: 18,464,768 || all params: 1,562,179,072 || trainable%: 1.1820
epoch 1/5: 0%| | 0/829 [00:00<?, ?it/s]/home/hack/Desktop/raptorx/projects/mule-detection/GraphToken/graphtoken/training.py:236: UserWarning: Converting a tensor with requires_grad=True to a scalar may lead to unexpected behavior.
Consider using tensor.detach() first. (Triggered internally at /\_\_w/pytorch/pytorch/torch/csrc/autograd/generated/python_variable_methods.cpp:822.)
loss=f"{float(loss):.4f}",
epoch 1/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:30<00:00, 1.84it/s, cls=0.0018, gen=0.0541, loss=0.0559]
validation epoch=1: {'loss': 0.33565002428006735, 'accuracy': 0.966183574879227, 'balanced_accuracy': 0.5, 'macro_f1': 0.4914004914004914}  
epoch 2/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:33<00:00, 1.83it/s, cls=0.0049, gen=0.0787, loss=0.0835]
validation epoch=2: {'loss': 0.15156896332225117, 'accuracy': 0.9758454106280193, 'balanced_accuracy': 0.7117857142857142, 'macro_f1': 0.7665237987818633}  
epoch 3/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:36<00:00, 1.82it/s, cls=0.0825, gen=0.0164, loss=0.0989]
validation epoch=3: {'loss': 0.14236349747821245, 'accuracy': 0.9758454106280193, 'balanced_accuracy': 0.6428571428571428, 'macro_f1': 0.7160493827160493}  
epoch 4/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:34<00:00, 1.82it/s, cls=0.0005, gen=0.0518, loss=0.0523]
validation epoch=4: {'loss': 0.132526988871737, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}  
epoch 5/5: 100%|███████████████████████████████████████████████████████████████████████████████████| 829/829 [07:32<00:00, 1.83it/s, cls=0.0012, gen=0.0003, loss=0.0015]
validation epoch=5: {'loss': 0.138870647776807, 'accuracy': 0.9806763285024155, 'balanced_accuracy': 0.7142857142857143, 'macro_f1': 0.7950495049504951}  
==> evaluate calls on data/test.jsonl
Loading weights: 100%|█████████████████████████████████████████████████████████████████████████████████████████████████████████████████| 338/338 [00:00<00:00, 522.84it/s]
{  
 "accuracy": 0.9758454106280193,
"balanced_accuracy": 0.6428571428571428,
"loss": 0.10000478595163888,
"macro_f1": 0.7160493827160493
}
