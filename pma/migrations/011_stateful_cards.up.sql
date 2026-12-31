-- 011_stateful_cards: 状态型卡片（project_status / progress）可以滚动更新。
--
-- ## 问题
--
-- cards 是 append-only 的事件表，这对「当时发生了什么」是对的：事件不可变。
-- 但 project_status / progress 记的不是事件，是**当前状态**。用 append-only 存状态，
-- 结果必然是「一堆互相矛盾的快照，谁也没标哪个是当前」——
-- 一张 11-04 的 project_status 一直说「某件事未做」，
-- 而 11-05 的进展早已写完，系统自己不知道哪张该信。
--
-- ## 三列各管一件事
--
-- `subject_key`：这张状态卡说的是**谁**。规范化后的主体键（项目名/任务名/学习目标）。
--   同一 subject_key + 同一 event_type 只应有一张 active 卡。没有它，
--   「更新到最新」这件事连比较的对象都没有，只能靠标题相似度猜。
--
-- `superseded_by`：被哪张卡取代。这是**单向指针**，从旧指向新。
--   只标记不改写：被取代卡的内容原样保留（历史要可回溯），
--   变的是它的 state（'superseded'）与「谁取代了我」。
--
-- `superseded_at`：什么时候被取代。用 updated_at 也能近似，但两个语义不同：
--   updated_at 是「这行最后一次被写」，superseded_at 是「它失去当前性」。
--   就地更新（不改 state）会推进 updated_at 而不该推进 superseded_at。
--
-- ## 为什么 state 不重建表加 CHECK
--
-- 'superseded' 是**系统态**，不是调用方可传的状态：payload 校验仍只认
-- CARD_STATES 那六个值。重建 cards 表（加 CHECK）要连带重建 FTS、外键与索引，
-- 代价远大于收益；而「调用方能不能写 superseded」由 schema 层挡住，
-- 不靠数据库的 CHECK —— 这与既有六态的处理方式一致。
--
-- ## 索引为什么是 (subject_key, state) 而不是只 subject_key
--
-- 建卡时的查询是「同 subject_key 且 state='active' 的那一张」，
-- 复合索引让这次查询直接命中，不必回表过滤。

ALTER TABLE cards ADD COLUMN subject_key TEXT;

ALTER TABLE cards ADD COLUMN superseded_by TEXT;

ALTER TABLE cards ADD COLUMN superseded_at TEXT;

CREATE INDEX IF NOT EXISTS idx_cards_subject ON cards(subject_key, state);

PRAGMA user_version = 11;
