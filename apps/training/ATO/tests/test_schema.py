import json

import pytest

from patternlab.ato.graphtoken.constants import (
    CONFIG_PATH,
    GRAPH_TOKEN,
    INSTRUCTIONS,
    KINDS,
    VARIANTS,
    options,
    prompt_text,
    render_prompt,
    variant_keys,
)
from patternlab.ato.graphtoken.schema import Config, config_from_dict, load_config


def test_config_file_matches_defaults():
    assert load_config(CONFIG_PATH).to_dict() == Config().to_dict()


def test_overrides_are_typed_and_applied():
    cfg = load_config(CONFIG_PATH, ["training.epochs=1", "training.folds=[0,2]", 'prompt.mix={"original": 1}',
                                    "llm.name=some/model", "training.lr_llm=1"])
    assert cfg.training.epochs == 1 and cfg.training.folds == [0, 2]
    assert cfg.prompt.mix == {"original": 1.0}
    assert cfg.llm.name == "some/model"
    assert isinstance(cfg.training.lr_llm, float)


@pytest.mark.parametrize(
    "override, error",
    [
        ("training.unknown=1", KeyError),
        ("training.epochs=\"two\"", TypeError),
        ("training.use_cache=true", KeyError),
        ("training.epochs=true", TypeError),
        ("training.pos_fraction=1.5", ValueError),
        ("training.select=\"middle\"", ValueError),
        ('evaluation.variants=["nonsense"]', ValueError),
        ('prompt.mix={"random": 1}', ValueError),
        ("tokenizer.heads=3", ValueError),
    ],
)
def test_invalid_configs_are_rejected(override, error):
    with pytest.raises(error):
        load_config(CONFIG_PATH, [override])


def test_config_round_trips_through_dict():
    cfg = load_config(CONFIG_PATH, ["training.epochs=3"])
    assert config_from_dict(json.loads(json.dumps(cfg.to_dict()))) == cfg


def test_instruction_bank_invariants():
    keys = [i.key for i in INSTRUCTIONS]
    assert len(keys) == len(set(keys))
    assert {i.kind for i in INSTRUCTIONS} == set(KINDS)
    for ins in INSTRUCTIONS:
        assert ins.ato_word != ins.benign_word
        assert prompt_text(ins).count(GRAPH_TOKEN) == 1
        head, _ = render_prompt(ins)
        assert ("Options:" in head) == (ins.kind != "random")
        assert set(options(ins)) == set(options(ins, swap=True)) == {ins.ato_word, ins.benign_word}
    for kind in ("rephrase", "relabel", "reverse"):
        assert any(i.kind == kind and not i.held_out for i in INSTRUCTIONS), f"{kind}: nothing to train on"
    for variant in VARIANTS:
        assert variant_keys(variant), f"{variant}: nothing to evaluate"
    assert not any(i.kind == "random" and not i.held_out for i in INSTRUCTIONS)


def test_reversed_questions_swap_the_answer_meaning():
    for ins in INSTRUCTIONS:
        if ins.kind == "reverse":
            assert ins.ato_word in ("No", "False")


def _cached_tokenizer():
    transformers = pytest.importorskip("transformers")
    try:
        return transformers.AutoTokenizer.from_pretrained(Config().llm.name, local_files_only=True)
    except OSError:
        pytest.skip("LLM tokenizer not in the local Hugging Face cache")


def test_prompt_bank_encoding():
    from patternlab.ato.graphtoken.dataset import PromptBank

    bank = PromptBank(_cached_tokenizer(), n_graph_tokens=7)
    for ins in INSTRUCTIONS:
        encoded = bank.encode(ins)
        assert encoded.ids.count(bank.graph_id) == 7
        assert encoded.ato_id != encoded.benign_id
        assert bank.encode(ins) is encoded  # cached
    custom = bank.custom("Is this login suspicious?", "Yes", "No")
    assert custom.ids.count(bank.graph_id) == 7
