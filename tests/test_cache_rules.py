from tomato.cache import same_question


def test_small_rewording_is_the_same_question():
    assert same_question("What is the capital of France?", "what's the capital of France")
    assert same_question("How do I reset my password?", "How can I reset my password please")
    assert same_question("How long do refunds take?", "how long does a refund take")


def test_extra_words_need_a_very_high_similarity():
    assert same_question("How do I reset my password?", "I forgot my password, how do I reset it?", similarity=0.955)
    assert not same_question("Benefits of tea?", "Benefits of green tea?", similarity=0.908)


def test_look_alikes_are_different_questions():
    assert not same_question("What is the capital of Austria?", "What is the capital of Australia?")
    assert not same_question("What is 17 + 25?", "What is 17 + 26?")
    assert not same_question("Can I cancel after delivery?", "Can I not cancel after delivery?")
    assert not same_question("How do I cancel my order?", "How do I track my order?")
    assert not same_question("Is it safe to eat raw eggs?", "Is it unsafe to eat raw eggs?")
    assert not same_question("Convert INR to USD", "Convert USD to INR")
    assert not same_question("What is 10 - 3?", "What is 10 + 3?")
