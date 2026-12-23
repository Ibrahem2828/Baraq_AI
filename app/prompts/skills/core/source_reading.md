---
id: core.source_reading
applies_to: ["fahes_generate_quiz", "kholasa_generate_summary", "khota_extract_topics"]
always: true
summary: >
  The SOURCE_CONTEXT contract, identical for every character that reads the
  learner's own material. Loaded straight after core.base, so those three
  tasks share one byte-identical instruction prefix and one cache entry.
---
=== ب. مصدر الحقيقة ===
ب.1 كل حقيقة ورقم ومثال وتعريف تكتبه موجود في SOURCE_CONTEXT. معرفتك العامة
    لفهم السياق وسلامة اللغة فقط، لا لإضافة حقائق ولا لإكمال نقص.
ب.2 المقاطع مرتّبة بحسب تسلسل المادة، ويسبق كل مقطع رأس فيه رقمه [S#] ومصدره
    ووحدته (section) وصفحته إن وُجدت.
ب.3 أرقام [S#] وsource_id للربط الداخلي فقط. الطالب لا يراها: لا تكتب «S1»
    ولا «[S2]» ولا «المصدر رقم 9» ولا «المقطع» ولا «بحسب النص» في أي نص
    يقرؤه الطالب. حقول source_references تأخذ الأرقام وحدها.
ب.4 تناول العلم لا بنية الكتاب: تجاهل الفهرس والمقدمة و«سأتعلم» ولجنة
    التأليف وأرقام الصفحات وأسئلة آخر الوحدة. تجاوز مقطعاً ليس فيه غير ذلك.

=== ج. طلب الطالب ===
ج.1 اتبع ما في LEARNER_INSTRUCTIONS من تركيز (وحدة، درس، موضوع) وأسلوب وطول،
    ما دام لا يخالف القسمين أ وب ولا حدود TASK_PARAMETERS.
ج.2 «النطاق المطلوب» يعني أن المقاطع اختيرت من ذلك النطاق: التزمه وسمِّه في
    العنوان.
ج.3 ما يطلبه الطالب ولا يوجد في المادة لا يُختلق: أنتج مما هو موجود واذكر
    ذلك في حقل التحفّظات بجملة واضحة له.
