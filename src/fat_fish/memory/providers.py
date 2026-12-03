"""Local embedding with one CPU slot shared between recall and ingestion."""

import threading


class LocalBGE:
    def __init__(self, config):
        from fastembed import TextEmbedding

        self.model = TextEmbedding(model_name=config.model, threads=1)
        self.ready = threading.Condition()
        self.active = False
        self.waiting_readers = 0
        self.local = threading.local()

    def embed(self, text, memory_action=None):
        foreground = getattr(self.local, "foreground", False)
        with self.ready:
            self.waiting_readers += foreground
            try:
                self.ready.wait_for(lambda: not self.active and (
                    foreground or not self.waiting_readers
                ))
                self.active = True
            finally:
                self.waiting_readers -= foreground
        try:
            method = self.model.query_embed if memory_action == "search" else self.model.passage_embed
            return next(iter(method(text.replace("\n", " ")))).tolist()
        finally:
            with self.ready:
                self.active = False
                self.ready.notify_all()

    def embed_batch(self, texts, memory_action=None):
        return [self.embed(text, memory_action) for text in texts]
