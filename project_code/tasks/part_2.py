# Task Manager (Beginner project) - code up to Part 2 of 7

# ===== RECAP: built in Part 1 =====
# Task Manager - Part 1: tasks are dictionaries stored in a list
tasks = []

def add_task(tasks, title, priority="medium"):
    next_id = 1
    for existing in tasks:
        if existing["id"] >= next_id:
            next_id = existing["id"] + 1
    task = {"id": next_id, "title": title, "priority": priority, "done": False}
    tasks.append(task)
    return task

add_task(tasks, "Learn Python functions", "high")
add_task(tasks, "Buy groceries")
add_task(tasks, "Read for 20 minutes", "low")
print(f"{len(tasks)} tasks created")
print(tasks[0])

# ===== NEW IN PART 2 (today's code) =====
# Task Manager - Part 2: show the tasks
def list_tasks(tasks):
    if not tasks:
        print("No tasks yet.")
        return
    for task in tasks:
        box = "[x]" if task["done"] else "[ ]"
        print(f"{task['id']:>2}. {box} {task['title']}  ({task['priority']})")

list_tasks(tasks)
