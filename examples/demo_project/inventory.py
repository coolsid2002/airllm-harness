"""A tiny inventory module for trying the harness: `testharness run "Write pytest tests for inventory.py"`."""


class OutOfStock(Exception):
    pass


class Inventory:
    def __init__(self):
        self._items: dict[str, int] = {}

    def add(self, sku: str, quantity: int) -> int:
        """Add stock for a SKU and return the new quantity. Quantity must be positive."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        self._items[sku] = self._items.get(sku, 0) + quantity
        return self._items[sku]

    def remove(self, sku: str, quantity: int) -> int:
        """Remove stock and return what's left. Raises OutOfStock if there isn't enough."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        available = self._items.get(sku, 0)
        if quantity > available:
            raise OutOfStock(f"{sku}: requested {quantity}, only {available} available")
        self._items[sku] = available - quantity
        if self._items[sku] == 0:
            del self._items[sku]
        return available - quantity

    def quantity(self, sku: str) -> int:
        return self._items.get(sku, 0)

    def total_units(self) -> int:
        return sum(self._items.values())
