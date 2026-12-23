---
id: optional.empty_lists
applies_to: ["kholasa_generate_summary"]
when: "not task_parameters.include_flashcards or not task_parameters.include_review_questions"
summary: >
  Tells the model to return the unrequested optional lists empty. Loaded only
  when at least one of them is off, so the fully-on request pays nothing for
  a rule it cannot use.
---
خ.ف.1 كل قائمة اختيارية لم تُطلب في TASK_PARAMETERS تُعاد فارغة.
