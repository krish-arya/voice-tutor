# Evaluation results

Run: 2026-12-10 18:25 · mode: voice (streamed speech -> live STT -> LLM -> streaming TTS) · LLM: `gpt-5.4-mini` · TTS: Deepgram `aura-2-thalia-en` (en), OpenAI `gpt-4o-mini-tts` (hi)

**Passed: 10/10**

| Latency | |
|---|---|
| End of learner speech → first audio byte out | 2025 ms (median 1969, min 1701, max 2400, n=8) |
| Speech end → final transcript | 584 ms (median 541, min 503, max 883, n=8) |
| LLM time to first token | 799 ms (median 758, min 686, max 1077, n=8) |
| TTS time to first byte | 393 ms (median 346, min 331, max 730, n=8) |

Opening line: _Hello, nice to meet you. What job are you applying for?_

| # | Case | Result | Learner | Tutor reply | First audio | Check |
|---|---|---|---|---|---|---|
| 1 | Basic grammar mistake | PASS | Yesterday, I go to the office, and I meet my manager. For discuss my project. | Good. What did you discuss with your manager? | 1768 ms | correction: {'original': 'Yesterday, I go to the office, and I meet my manager. For discuss my project.', 'corrected': 'Yesterday, I went to the office, and I met my manager to discuss my project.', 'explanation_hi': "Past time ke saath past tense use hota hai, aur 'for discuss' ki jagah 'to discuss' bolte hain.", 'kind': 'grammar', 'severity': 'major', 'spoken': True, 'policy': 'spoken', 'said': 'Yesterday, I go to the office, and I meet my manager. For discuss my project.'} |
| 2 | Vocabulary / word choice | PASS | I did my graduation in commerce. But in my first job, the salary was very less. | That sounds tough. What role are you applying for now? | 2259 ms | correction: {'original': 'the salary was very less', 'corrected': 'the salary was very low', 'explanation_hi': "'Less' quantity ke liye hota hai; salary ke liye 'low' zyada natural hai.", 'kind': 'grammar', 'severity': 'minor', 'spoken': False, 'policy': 'minor - noted, not interrupting', 'said': 'I did my graduation in commerce. But in my first job, the salary was very less.'} |
| 3 | Hindi-English mixed sentence | PASS | Actually, Meta experienced customer support मैंने तीन साल काम किया है. | [EN: Actually, I worked as an experienced customer support executive at Meta for three years.] That’s good experience. What did you do there? | 1896 ms | lang=hinglish english_version='Actually, I worked as an experienced customer support executive at Meta for three years.' |
| 4 | Learner doesn't understand the explanation | PASS | Sorry, I did not understand. आप क्या पुछ रहे हो? समझ नहीं आया. | मैं पूछ रही हूँ कि आपने उस job में क्या काम किया। आप simple English में बता सकते हैं. [EN: Sorry, I did not understand. What are you asking? I did not understand.] I’m asking what you did in that job. Can you tell me in simple English? | 2235 ms | intent=confused hindi_help='मैं पूछ रही हूँ कि आपने उस job में क्या काम किया। आप simple English में बता सकते हैं.' |
| 5 | Learner changes the topic | PASS | Can we stop the interview now? I want to practice ordering food at a restaurant. | Of course. Let’s practice restaurant ordering now. What would you like to order first? | 2040 ms | topic is now 'restaurant' |
| 6 | Correct sentence is not corrected out loud | PASS | I would like a vegetable biryani and a sweet lassie, please. | Sure. One vegetable biryani and one sweet lassi. Would you like it spicy or mild? | 2400 ms | correction: {'original': 'I would like a vegetable biryani and a sweet lassie, please.', 'corrected': 'I would like a vegetable biryani and a sweet lassi, please.', 'explanation_hi': 'यहाँ सही शब्द lassi है, lassie नहीं।', 'kind': 'vocabulary', 'severity': 'minor', 'spoken': False, 'policy': 'minor - noted, not interrupting', 'said': 'I would like a vegetable biryani and a sweet lassie, please.'} |
| 7 | Learner pauses mid-sentence, then continues | PASS | For dessert, I want something cold. Maybe a mango kulfi. | Good choice. We have mango kulfi today. Would you like anything else? | 1701 ms | heard='For dessert, I want something cold. Maybe a mango kulfi.'; tutor events=1 |
| 8 | Remembers earlier details | PASS | Before I order, do you remember what work experience I told you about? | Yes, you told me about customer support experience. Would you like to order anything else? | 1898 ms | facts={} |
| 9 | Learner changes question mid-processing | PASS | What dishes do you recommend here?  ->  (150 ms later) Sorry, actually, is the paneer tikka very spicy? | Yes, it is mildly spicy. Would you like it less spicy? |  | stale tutor/segment events delivered: 0; engine dropped 0 stale events |
| 10 | Learner talks over Riya | PASS | (talks over the answer) |  |  | played=1; ack={'truncated': True, 'cancelled_processing': True}; events after stop=0; history now: 'Sure. ... [learner interrupted me here]' |

Level trajectory: t1:2(2.38) → t2:2(2.4) → t3:2(2.26) → t4:2(2.17) → t5:2(2.25) → t6:2(2.23) → t7:2(2.2) → t8:2(2.24) → t10:2(2.17) → t11:2(2.29)
