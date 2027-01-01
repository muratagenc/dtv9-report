class Client:
    def __init__(self, budget):
        self.budget = budget

    def call(self, fn):
        """Call fn(); on an exception retry while the shared budget allows, else re-raise. The first attempt never
        needs budget."""
        while True:
            try:
                return fn()
            except Exception:
                if not self.budget.take():
                    raise
