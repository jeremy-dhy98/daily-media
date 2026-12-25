# Task Manager (Beginner project) - code up to Part 3 of 7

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

# ===== RECAP: built in Part 2 =====
# Task Manager - Part 2: show the tasks
def list_tasks(tasks):
    if not tasks:
        print("No tasks yet.")
        return
    for task in tasks:
        box = "[x]" if task["done"] else "[ ]"
        print(f"{task['id']:>2}. {box} {task['title']}  ({task['priority']})")

list_tasks(tasks)

# ===== NEW IN PART 3 (today's code) =====
# Task Manager - Part 3: complete and delete
def complete_task(tasks, task_id):
    for task in tasks:
        if task["id"] == task_id:
            task["done"] = True
            return True
    return False

def delete_task(tasks, task_id):
    for task in tasks:
        if task["id"] == task_id:
            tasks.remove(task)
            return True
    return False

print(complete_task(tasks, 1))
print(delete_task(tasks, 2))
print(delete_task(tasks, 99))     # no such id
list_tasks(tasks)
